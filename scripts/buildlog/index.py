"""The SQLite index over the build log's JSON lines.

Each schema has a derived index file. The JSON lines are the permanent record.
`buildlog reindex` rebuilds the current schema from those lines.
Each query updates a present index with complete rows after its saved file offsets.
File marks detect replacement or truncation and force a new read from the start.

An exclusive flock on <root>/index.lock permits one updater at a time.
BEGIN IMMEDIATE and a busy timeout protect index transactions.
A missing index is built in a staging file under its own lock, then moved in complete.
On natedev only `buildlog hourly` and `buildlog reindex` build it. Until then, readers use the
newest older complete index.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, BinaryIO, TypeGuard, TypedDict, cast
from urllib.parse import quote

from scripts.build_hold.override_guard import SharedStateRefused, shared_state_access
from scripts.buildlog import store, parse

from scripts.lib import conf

if TYPE_CHECKING:
    from scripts.test_times.gate_record import ReadSetField

SCHEMA_VERSION = 47


# These indexes support repeated queries over the current schema.
COST_INDEXES = (
    "CREATE INDEX IF NOT EXISTS steps_linked_started ON steps (started_at, host) WHERE step_link IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS steps_linked_result ON steps"
    + " (step_link, is_final_result, ended_at DESC, id DESC) WHERE step_link IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS steps_session_previous ON steps (session, started_at_us DESC, id DESC) WHERE step = 'nextest'",
    "CREATE INDEX IF NOT EXISTS steps_execution_end ON steps ((unixepoch(started_at,'subsec') + duration_s)) WHERE duration_s > 0",
    "CREATE INDEX IF NOT EXISTS steps_wait_started ON steps ((unixepoch(started_at,'subsec'))) WHERE mem_wait_s > 0",
    "CREATE INDEX IF NOT EXISTS calls_copy ON calls (copy, id)",
    "CREATE INDEX IF NOT EXISTS steps_build_group_history ON steps"
    + " (host, build_history_group, build_base, started_at_us) WHERE finished_s IS NOT NULL",
)
# Each step field that the cost queries read. The time comes first, because the queries select a time window.
COST_STEP_COLUMNS = (
    "started_at", "id", "target", "host", "step", "duration_s", "mem_wait_s", "status", "crates_compiled", "session",
    "worktree", "repo", "build_base", "tree_key", "started_at_us", "call_id", "caller", "repo_identity", "peak_mem_bytes",
)
# SQLite uses a partial index only when the query condition implies the index condition. A bound value does not prove that.
FAILED_TESTS = "status IN ('failed','timed_out')"
CLOUD_GATE_RUNS = f"source = '{store.CLOUD_GATE_SOURCE}'"
# An update installs these indexes on the current file. They are not in the schema hash, so the file is not built again.
UNHASHED_INDEXES = (
    # Include the filter columns so SQLite can use a covering search.
    "CREATE INDEX IF NOT EXISTS gate_modules_passing_history ON gate_modules"
    + " (suite, module, started_at DESC, run_id DESC, attempt DESC, wall_s, status, restart)"
    + " WHERE status = 0 AND restart = '' AND wall_s > 0",
    "CREATE INDEX IF NOT EXISTS gate_runs_passing_history ON gate_runs"
    + " (vcpus, max_jobs, started_at DESC, id DESC, wall_s)"
    + " WHERE status = 0 AND aborted = 0 AND selection = 'full' AND step = 'gate' AND wall_s > 0 AND modules_run > 0",
    # The full step row holds the observed test names, which are large. A covering search does not read them.
    f"CREATE INDEX IF NOT EXISTS steps_cost_window ON steps ({', '.join(COST_STEP_COLUMNS)})",
    f"CREATE INDEX IF NOT EXISTS tests_failed ON tests (step_id, status, test) WHERE {FAILED_TESTS}",
    f"CREATE INDEX IF NOT EXISTS gate_runs_cloud_files ON gate_runs (src) WHERE {CLOUD_GATE_RUNS}",
    # The first event of a monthly log is one index entry.
    "CREATE INDEX IF NOT EXISTS steps_first_event ON steps (src, unixepoch(started_at,'subsec'))",
    "CREATE INDEX IF NOT EXISTS calls_first_event ON calls (src, unixepoch(started_at,'subsec'))",
)
# Step and call fields under a former name, read as the current name.
FORMER_FIELDS = (("seat", "worker"), ("delegate_session", "unit_session"))
LOCK_NAME = "index.lock"
# The update lock holder writes this file. The index file stays unchanged when no line is new.
READ_STARTED_NAME = "index.read_started"
INDEX_PREFIX = "index"
INDEX_SUFFIX = ".sqlite"
INDEX_PATTERN = re.compile(rf"{INDEX_PREFIX}(-[0-9a-f]{{64}})?{re.escape(INDEX_SUFFIX)}")
# No current code opens this name. Remove this rule when no host holds the file.
LEGACY_INDEX_NAME = f"{INDEX_PREFIX}{INDEX_SUFFIX}"
INDEX_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")
BOOKKEEPING_TABLES = {
    "meta": "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)",
    "files": "CREATE TABLE files (path TEXT PRIMARY KEY, offset INTEGER, marks TEXT)",
    # Most modules read the same files in each run, so each distinct sorted JSON list is kept once.
    "gate_read_sets": "CREATE TABLE gate_read_sets (id INTEGER PRIMARY KEY, digest BLOB NOT NULL UNIQUE, value TEXT NOT NULL)",
}
READ_SETS_ABOUT = "distinct sorted JSON read lists; gate_modules names each list by id"
STAGING_SUFFIX = ".building"
BUILD_LOCK_SUFFIX = ".build-lock"
MARK_BYTES = 256
BUSY_TIMEOUT_MS = 30_000
# A Mac "no tests to run" (status 4) and a natedev nextest step stopped because
# a Mac copy of its call finished first keep their raw status without counting.
COUNTED_FAILURE = (
    "status != 0 AND NOT (caller IS 'verify-mac' AND step IS 'nextest' AND status = 4)"
    + " AND NOT (host IS 'natedev' AND step IS 'nextest'"
    + " AND call_id IN (SELECT id FROM calls WHERE copy = 'won'))"
)

Column = tuple[str, str, str]


class GateChildContext(TypedDict):
    run_id: object
    src: str
    host: object
    started_at: object


class GateTestOwner(GateChildContext):
    suite: object
    module: object
    attempt: object


class JobRunState(StrEnum):
    RAN = "ran"
    SKIPPED = "skipped"
    CARRIED_OVER = "carried_over"


PLACEMENT_COLUMNS: list[Column] = [
    ("step_link", "TEXT", "call and placement episode; NULL for older rows"),
    ("placement_episode", "TEXT", "queue placement episode"),
    ("placement_attempt", "TEXT", "queue execution attempt"),
    ("execution_generation", "TEXT", "verified deployment, start, and boot identity"),
    ("source_key", "TEXT", "source key bound to the captured commit"),
    ("source_commit", "TEXT", "full captured commit; distinct from the verify source key"),
    ("toolchain_identity", "TEXT", "source toolchain fingerprint; distinct from rustc -V"),
    ("attempt_role", "TEXT", "remote or fallback; NULL for older rows"),
    ("is_final_result", "INTEGER", "1 for the selected result, 0 for a lost attempt; NULL for older rows"),
]


STEP_COLUMNS: list[Column] = [
    ("id", "TEXT PRIMARY KEY", "host-UTC time-random"),
    ("src", "TEXT", "the JSON lines file the row came from, relative to the root"),
    ("host", "TEXT", "the host that ran the step"),
    ("started_at", "TEXT", "UTC ISO time; date(started_at,'localtime') gives the local day"),
    ("ended_at", "TEXT", "UTC ISO time"),
    ("duration_s", "REAL", "wall time of the step"),
    ("mem_wait_s", "INTEGER", "seconds the step waited for memory before it started"),
    ("slice", "TEXT", "builds when the scope ran, fallback when it failed, none when no scope was tried"),
    ("step", "TEXT", "clippy, mend, doc, fmt, nextest, check, sweep, or the program run"),
    ("argv", "TEXT", "the command as a JSON array"),
    ("build_base", "TEXT", "normalized cargo command, profile, target, package scope and features; NULL for non-cargo"),
    ("build_items", "TEXT", "sorted JSON target selectors; [] for cargo's default selection, NULL for non-cargo"),
    ("cwd", "TEXT", "where it ran"),
    ("target_dir", "TEXT NOT NULL", "absolute target folder, none, unresolved, or legacy unknown/unset"),
    ("target_folder", "TEXT", "absolute target_dir, NULL when the folder is not known"),
    ("repo_identity", "TEXT NOT NULL", "admission's repository key, or unknown"),
    ("repo_path", "TEXT", "the repo every worktree shares (parent of the git common dir)"),
    ("repo", "TEXT", "repo_path's folder name: hana, cargo-port, ..."),
    ("worktree", "TEXT", "the worktree's top folder"),
    ("worktree_name", "TEXT", "worktree's folder name"),
    ("branch", "TEXT", "branch, or 'detached'"),
    ("sha", "TEXT", "short commit"),
    (
        "tree_key",
        "TEXT",
        "sha256 of the files the step saw (HEAD's tree plus every changed path's content, treekey.py);"
        + " NULL when they changed during the step or are unknown. `buildlog tree-key [dir]` prints a folder's",
    ),
    ("tree_changed", "INTEGER", "1 when the files changed during the step (fmt, mend --fix, an edit), 0 when not, NULL when unknown"),
    ("caller", "TEXT", "verify, cargo-port, validate_ci (push gate), brp-launch (build and app start), agent, alias, unknown"),
    ("worker", "TEXT", "worker role (UNIT_TEAM_ROLE)"),
    ("unit_session", "TEXT", "unit session folder name"),
    ("session", "TEXT", "Claude Code session id or Codex thread id"),
    ("call_id", "TEXT", "calls.id of the verify.sh call that ran this step"),
    ("tty", "INTEGER", "1 when a terminal watched it; then no log facts are recorded"),
    ("status", "INTEGER", "exit status; 128+n for signal n"),
    ("rustc", "TEXT", "rustc -V for the step's toolchain"),
    ("peak_mem_bytes", "INTEGER", "cgroup memory.peak on the execution host, including page cache"),
    ("test_phase_charge_bytes", "INTEGER", "charge admission used for the test phase; NULL when no charge was recorded"),
    ("mem_stall_some_s", "REAL", "seconds at least one task waited on memory; natedev only"),
    ("mem_stall_full_s", "REAL", "seconds every task waited on memory; natedev only"),
    ("finished_s", "REAL", "cargo's own 'Finished ... in' build time (mend: its check time)"),
    ("crates_compiled", "INTEGER", "Compiling/Checking/Documenting lines"),
    ("compiled_crate_names", "TEXT", "JSON crate names in counted log order; NULL when unmeasured"),
    ("warnings", "INTEGER", "distinct warning diagnostics"),
    ("errors", "INTEGER", "distinct error diagnostics"),
    ("tests_run", "INTEGER", "nextest Summary: tests run"),
    ("tests_passed", "INTEGER", "passed, flaky included"),
    ("tests_failed", "INTEGER", "failed, timed out included"),
    ("tests_skipped", "INTEGER", "skipped"),
    ("tests_flaky", "INTEGER", "passed on a retry"),
    ("tests_retried", "INTEGER", "tests that took more than one attempt"),
    ("observed_tests", "TEXT", "JSON test names by nextest binary ID and whether all results appeared"),
    ("mend_fixes", "INTEGER", "fixes 'mend: applied' reports; 0 when none were available"),
    ("mend_check_s", "REAL", "mend's cargo check time"),
    ("mend_s", "REAL", "mend's own analysis time"),
    ("sweep_freed_bytes", "INTEGER", "bytes lint sweep removed"),
    ("log", "TEXT", "gzipped output of a failed step, relative to the root"),
    ("started_at_us", "INTEGER", "UTC epoch microseconds; strict instant order for build history"),
    ("test_build_key", "TEXT", "verify test Cargo build-input key, excluding nextest run-only selection; NULL for older or changed builds"),
    ("scope_resources", "TEXT", "JSON own-scope CPU (excludes sccache.service compiles) and IO counters"),
    ("target", "TEXT", "the configured build target; NULL for legacy records"),
    ("target_directory", "TEXT NOT NULL", "resolved Cargo artifact root; unknown when the record has no output pair"),
    ("build_directory", "TEXT NOT NULL", "resolved Cargo intermediate root; unknown when the record has no output pair"),
    ("build_history_group", "TEXT", "real folder or legacy checkout group; NULL for none or unresolved"),
    ("identity_derived", "INTEGER NOT NULL DEFAULT 0", "1 when the index derives the repository key from the call"),
    *PLACEMENT_COLUMNS,
]

TEST_COLUMNS: list[Column] = [
    ("step_id", "TEXT", "steps.id"),
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "host"),
    ("started_at", "TEXT", "the step's start"),
    ("repo", "TEXT", "repo name"),
    ("branch", "TEXT", "branch"),
    ("binary", "TEXT", "nextest binary id: crate, crate::test_target, crate::bin/name"),
    ("test", "TEXT", "test path, tests::name"),
    ("status", "TEXT", "passed, failed, flaky (passed on a retry), timed_out"),
    ("attempts", "INTEGER", "attempts made"),
    ("duration_s", "REAL", "the last attempt's time"),
    ("slow", "INTEGER", "1 when nextest reported it SLOW"),
]

GATE_RUN_COLUMNS: list[Column] = [
    ("vcpus", "INTEGER", "vCPU count; absent for old records"),
    ("step", "TEXT", "test-affected or gate; empty for old records"),
    ("id", "TEXT PRIMARY KEY", "gate run identity"),
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "host"),
    ("started_at", "TEXT", "UTC ISO start time"),
    ("ended_at", "TEXT", "UTC ISO end time"),
    ("wall_s", "REAL", "wall time of the run"),
    ("hold_wait_s", "REAL", "seconds spent waiting for a build hold"),
    ("selection", "TEXT", "full, affected, or reused"),
    ("reason", "TEXT", "reason for the selection"),
    ("status", "INTEGER", "exit status"),
    ("max_jobs", "INTEGER", "maximum number of concurrent jobs"),
    ("peak_mib", "REAL", "peak memory in MiB"),
    ("cap_mib", "REAL", "runner memory governor in MiB"),
    ("checkout", "TEXT", "checkout path"),
    ("branch", "TEXT", "branch"),
    ("sha", "TEXT", "commit"),
    ("tree", "TEXT", "tree identity"),
    ("source", "TEXT", "tests-only or checkpoint"),
    ("aborted", "INTEGER", "1 when the run was aborted"),
    ("dirty", "INTEGER", "1 when the checkout had changes"),
    ("modules_run", "INTEGER", "distinct test modules; excludes the type job"),
    ("tests_run", "INTEGER", "recorded sum of tests across module attempts"),
    ("slow_test_s", "REAL", "threshold used to retain passing test times"),
]

GATE_SUITE_COLUMNS: list[Column] = [
    ("run_id", "TEXT", "gate_runs.id"),
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "host"),
    ("started_at", "TEXT", "the run's start"),
    ("suite", "TEXT", "suite name"),
    ("wall_s", "REAL", "wall time of the suite"),
    ("status", "INTEGER", "exit status"),
]

GATE_MODULE_COLUMNS: list[Column] = [
    ("run_id", "TEXT", "gate_runs.id"),
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "host"),
    ("started_at", "TEXT", "the run's start"),
    ("module_started_at", "TEXT", "the module attempt's start, UTC ISO; NULL when not recorded"),
    ("module_ended_at", "TEXT", "the module attempt's end, UTC ISO; NULL when not recorded"),
    ("suite", "TEXT", "suite name"),
    ("module", "TEXT", "test module; basedpyright for the types suite"),
    ("attempt", "INTEGER", "execution number from 1; includes hold restarts and reruns"),
    ("restart", "TEXT", "hold when a build hold stopped the attempt; empty otherwise"),
    ("times_missing", "TEXT", "reason test times are missing; empty when present"),
    ("log", "TEXT", "gzipped output of a failed attempt; empty otherwise"),
    ("wall_s", "REAL", "wall time of the module"),
    ("cpu_s", "REAL", "user and system CPU seconds"),
    ("peak_mib", "REAL", "peak memory in MiB"),
    ("status", "INTEGER", "exit status"),
    ("tests_run", "INTEGER", "tests run"),
    ("failures", "INTEGER", "test failures"),
    ("errors", "INTEGER", "test errors"),
    ("skipped", "INTEGER", "skipped tests"),
    ("tests_s", "REAL", "sum of all test times"),
    ("config_reads", "TEXT", "sorted JSON config stems; [] records no reads, NULL means no record"),
    ("folder_scans_set", "INTEGER", "gate_read_sets.id of the sorted JSON repository folders; NULL means no record"),
    ("content_reads_set", "INTEGER", "gate_read_sets.id of the sorted JSON repository file reads; NULL means no record"),
    ("used_reads_set", "INTEGER", "gate_read_sets.id of the sorted JSON used reads for this attempt; NULL means no record"),
]

GATE_TEST_COLUMNS: list[Column] = [
    ("run_id", "TEXT", "gate_runs.id"),
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "host"),
    ("started_at", "TEXT", "the run's start"),
    ("suite", "TEXT", "suite name"),
    ("module", "TEXT", "test module"),
    ("attempt", "INTEGER", "module execution number from 1"),
    ("test", "TEXT", "test identity without the module name"),
    ("duration_s", "REAL", "test time in seconds"),
    ("status", "TEXT", "pass, fail, error, skip, expected_failure, or unexpected_success"),
]

CALL_COLUMNS: list[Column] = [
    ("id", "TEXT PRIMARY KEY", "BUILDLOG_CALL_ID; steps.call_id points here"),
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "host"),
    ("started_at", "TEXT", "UTC ISO"),
    ("ended_at", "TEXT", "UTC ISO"),
    ("tool", "TEXT", "verify.sh (an agent's call), port-lint (cargo-port's lint command)"),
    ("caller", "TEXT", "verify for verify.sh (NULL before 2026-10-02), cargo-port for port-lint"),
    ("command", "TEXT", "'lint hana', 'test hana_diegetic', 'port-lint clippy', ..."),
    ("verb", "TEXT", "verify.sh: check, test, lint, fmt, example, example-test, final; port-lint: clippy, mend, sweep"),
    ("package", "TEXT", "the named package, or workspace"),
    (
        "outcome",
        "TEXT",
        "ran, failed, interrupted, reused (a recorded pass), replayed (a recorded failure),"
        + " deferred (port-lint: an agent or a cargo was busy in the worktree),"
        + " superseded (a newer call of the same verb from the same worker replaced it in the token queue)",
    ),
    ("status", "INTEGER", "exit status, NULL when unknown or interrupted"),
    ("cached", "INTEGER", "1 when the call could use a pass record (a worker session's test or lint)"),
    ("wait_s", "INTEGER", "seconds from script start until the run began"),
    ("token_wait_s", "INTEGER", "seconds spent acquiring the cargo token, a wait that timed out included; 0 when verify.sh sought none"),
    ("mac", "TEXT", "passed (natedev confirmed it; before 2026-10-16), passed_filter, passed_full (ended the call), failed, lost or declined when Mac offload ran or was considered"),
    ("mac_reason", "TEXT", "why Mac offload declined or had no usable result"),
    ("mac_holder", "TEXT", "busy decline: the claim what, leftovers or unreadable; NULL in old rows"),
    (
        "local_reason",
        "TEXT",
        "why the test had to run on natedev (a producer's natedev pin or the configuration); empty otherwise",
    ),
    ("mac_s", "REAL", "seconds spent deciding or running on the Mac"),
    ("target", "TEXT", "where the call was when it ended: mac, natedev, or empty"),
    ("hold_wait_s", "REAL", "seconds waited on a held target, each declined Mac retry included; memory waits are not counted"),
    (
        "copy",
        "TEXT",
        "Mac copy of a still-compiling natedev test: won, natedev_won, gave_way, declined or lost (passed_full before 2026-10-16)"
        + " (the last copy's outcome); empty when no copy started, NULL in old rows",
    ),
    ("copy_s", "REAL", "seconds Mac copies of this call held the Mac, every copy summed"),
    ("copy_count", "INTEGER", "Mac copies started for this call"),
    ("copy_natedev_s", "REAL", "seconds the natedev nextest step had run (from its first cargo line) when the result was decided"),
    ("wall_s", "INTEGER", "reported wall time in seconds"),
    ("build_s", "INTEGER", "cargo's own build seconds, NULL when unmeasured"),
    ("saved_s", "INTEGER", "seconds a reused or replayed record saved"),
    ("mem_kills", "INTEGER", "memory-killed attempts during this verify.sh call"),
    ("mem_kill_stopped", "INTEGER", "1 when a step was killed for memory twice and stopped this verify.sh call"),
    ("reuses", "TEXT", "port-lint: steps.id of the step a reused or replayed call stood in for"),
    ("reason", "TEXT", "port-lint: the line a deferred call printed, naming who was busy"),
    ("cwd", "TEXT", "where it ran"),
    ("repo_path", "TEXT", "repo every worktree shares"),
    ("repo", "TEXT", "repo name"),
    ("worktree", "TEXT", "worktree top folder"),
    ("worktree_name", "TEXT", "worktree folder name"),
    ("branch", "TEXT", "branch"),
    ("sha", "TEXT", "short commit"),
    ("worker", "TEXT", "worker role"),
    ("unit_session", "TEXT", "unit session folder name"),
    ("session", "TEXT", "Claude Code session or Codex thread"),
    ("backfilled", "INTEGER", "1 when copied from the old events.jsonl ledger"),
]

CI_RUN_COLUMNS: list[Column] = [
    ("run_id", "INTEGER", "GitHub workflow run id"),
    ("attempt", "INTEGER", "run attempt; (run_id, attempt) is the key"),
    ("src", "TEXT", "source file"),
    ("repo", "TEXT", "owner/name"),
    ("workflow", "TEXT", "workflow name"),
    ("event", "TEXT", "push, pull_request, ..."),
    ("branch", "TEXT", "head branch"),
    ("sha", "TEXT", "head commit"),
    ("status", "TEXT", "completed"),
    ("conclusion", "TEXT", "success, failure, cancelled, skipped"),
    ("created_at", "TEXT", "UTC ISO"),
    ("started_at", "TEXT", "UTC ISO"),
    ("updated_at", "TEXT", "UTC ISO"),
    ("duration_s", "REAL", "updated_at - started_at"),
    ("url", "TEXT", "run page"),
    ("jobs", "INTEGER", "jobs in the attempt"),
]

CI_JOB_COLUMNS: list[Column] = [
    ("job_id", "INTEGER PRIMARY KEY", "GitHub job id"),
    ("src", "TEXT", "source file"),
    ("run_id", "INTEGER", "ci_runs.run_id"),
    ("attempt", "INTEGER", "ci_runs.attempt"),
    ("workflow", "TEXT", "workflow name"),
    ("name", "TEXT", "job name"),
    ("branch", "TEXT", "head branch"),
    ("status", "TEXT", "completed"),
    ("conclusion", "TEXT", "success, failure, cancelled, skipped"),
    (
        "run_state",
        "TEXT",
        "ran, skipped, or carried_over; an attempt above 1 is carried over when started_at precedes created_at",
    ),
    ("created_at", "TEXT", "queued at, UTC ISO"),
    ("started_at", "TEXT", "UTC ISO"),
    ("completed_at", "TEXT", "UTC ISO"),
    ("duration_s", "REAL", "completed_at - started_at; NULL when skipped or carried over"),
    ("queued_s", "REAL", "started_at - created_at; NULL when skipped, carried over, or stamps give no queue time"),
    ("runner", "TEXT", "runner name"),
    ("labels", "TEXT", "runner labels, comma separated"),
]

CI_STEP_COLUMNS: list[Column] = [
    ("job_id", "INTEGER", "ci_jobs.job_id"),
    ("number", "INTEGER", "step number; (job_id, number) is the key"),
    ("src", "TEXT", "source file"),
    ("run_id", "INTEGER", "ci_runs.run_id"),
    ("name", "TEXT", "step name"),
    ("status", "TEXT", "completed"),
    ("conclusion", "TEXT", "success, failure, skipped"),
    ("started_at", "TEXT", "UTC ISO"),
    ("completed_at", "TEXT", "UTC ISO"),
    ("duration_s", "REAL", "completed_at - started_at"),
]

SAMPLE_COLUMNS: list[Column] = [
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "machine's short host name"),
    ("at", "TEXT", "UTC ISO sample time"),
    ("boot_id", "TEXT", "Linux boot ID; changed ID marks a reboot"),
    ("mem_used_bytes", "INTEGER", "MemTotal minus MemAvailable"),
    ("swap_used_bytes", "INTEGER", "SwapTotal minus SwapFree"),
    ("builds_anon_bytes", "INTEGER", "anon memory in the user builds.slice; process memory"),
    ("sccache_in_service", "INTEGER", "1 when sccache.service has a process, 0 when empty, NULL without builds.slice"),
    ("ci_anon_bytes", "INTEGER", "anon memory in hana-ci.slice; process memory"),
    ("stall_some_us", "INTEGER", "machine memory some stall counter since boot, microseconds"),
    ("stall_full_us", "INTEGER", "machine memory full stall counter since boot, microseconds"),
    ("cpu_stall_some_us", "INTEGER", "machine CPU some stall counter since boot, microseconds; NULL when not recorded"),
    ("cpu_stall_full_us", "INTEGER", "machine CPU full stall counter since boot, microseconds; NULL when not recorded"),
    ("io_stall_some_us", "INTEGER", "machine IO some stall counter since boot, microseconds; NULL when not recorded"),
    ("io_stall_full_us", "INTEGER", "machine IO full stall counter since boot, microseconds; NULL when not recorded"),
    ("cpu_idle_ticks", "INTEGER", "CPU idle ticks since boot from /proc/stat, USER_HZ; NULL when not recorded"),
    ("cpu_iowait_ticks", "INTEGER", "CPU iowait ticks since boot from /proc/stat, USER_HZ; NULL when not recorded"),
    ("cpu_total_ticks", "INTEGER", "CPU total ticks since boot from /proc/stat, USER_HZ, excluding guest fields; NULL when not recorded"),
    ("power_profile", "TEXT", "power-profiles-daemon profile; NULL when not recorded"),
    ("power_profile_since", "TEXT", "UTC ISO mtime of the daemon's state file: when the profile was set"),
    ("slices", "TEXT", "JSON raw builds and CI slice readings; memory.current is the whole held charge"),
    ("filesystem", "TEXT", "JSON filesystem free/used/total and top-layer device identity"),
    ("jobserver", "TEXT", "JSON free pool tokens, not CPUs in use; measured or unavailable"),
    ("zram", "TEXT", "JSON zram storage at the sample time"),
]

SCCACHE_SAMPLE_COLUMNS: list[Column] = [
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "machine's short host name"),
    ("at", "TEXT", "UTC ISO sample time"),
    ("boot_id", "TEXT", "kernel boot ID for the server start time"),
    ("server_started_us", "INTEGER", "service main process start in microseconds since boot"),
    ("rust_compile_requests", "INTEGER", "Rust cache hits plus misses since server start"),
    ("rust_hits", "INTEGER", "Rust cache hits since server start"),
    ("rust_misses", "INTEGER", "Rust cache misses since server start"),
    ("rust_hit_rate", "REAL", "Rust hit fraction since server start; NULL without requests"),
    ("cache_size", "INTEGER", "cache disk use in bytes; NULL when unavailable"),
    ("max_cache_size", "INTEGER", "cache capacity in bytes; NULL when unavailable"),
]

MEMORY_SNAPSHOT_COLUMNS: list[Column] = [
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "machine's short host name"),
    ("at", "TEXT", "UTC ISO snapshot time"),
    ("slices", "TEXT", "JSON cgroup events, peaks and limits by slice"),
    ("zram", "TEXT", "JSON zram storage at the snapshot time"),
]

HOLD_EVENT_COLUMNS: list[Column] = [
    ("src", "TEXT", "the source file; forgetting it removes this event only"),
    ("at", "TEXT", "UTC instant of the file change, taken under its lock"),
    ("host", "TEXT", "the machine that ran the command"),
    ("target", "TEXT", "mac or natedev"),
    ("event", "TEXT", "began or ended"),
    ("hold_key", "TEXT", "the hold identity on its host and target: holder file key or Mac block since"),
    ("holder", "TEXT", "the name to show"),
    ("reason", "TEXT", "the reason given when the hold began"),
    ("until", "TEXT", "the planned end; empty when none was given"),
]

HOLD_BUILD_COLUMNS: list[Column] = [
    ("action", "TEXT", "audit or stopped; old records read as audit"),
    ("src", "TEXT", "source file for this hold's audit rows"),
    ("id", "TEXT", "build identity from boot id, pid and process start time"),
    ("at", "TEXT", "UTC instant when the audit first recorded this build for this hold"),
    ("host", "TEXT", "machine that ran the build"),
    ("hold_key", "TEXT", "holder file key"),
    ("hold_since", "TEXT", "holder file since instant; a new hold gets new rows"),
    ("boot_id", "TEXT", "kernel boot id; process start times are relative to this boot"),
    ("pid", "INTEGER", "top cargo or nextest pid, or a compiler with no cargo ancestor"),
    ("proc_start", "TEXT", "process start time in clock ticks since boot; guards pid reuse"),
    ("class", "TEXT", "other_session or no_session; holder and admitted builds are not recorded"),
    ("session", "TEXT", "owning session id or ancestor identity; empty for no_session"),
    ("command", "TEXT", "build arguments as shell text"),
    ("cwd", "TEXT", "build working directory; empty when it cannot be read"),
]

MAC_IDLE_COLUMNS: list[Column] = [
    ("id", "TEXT PRIMARY KEY", "host, call and cause identity; one row per cause per call"),
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "watch host"),
    ("at", "TEXT", "UTC instant when the watch acted"),
    ("call_id", "TEXT", "verify call; joins calls.id after the call ends"),
    ("pid", "INTEGER", "verify process id"),
    ("proc_start", "TEXT", "process start ticks; guards pid reuse"),
    ("session", "TEXT", "live call session; rows before 2026-11-15 only"),
    ("repo", "TEXT", "call repository path"),
    ("package", "TEXT", "test package"),
    ("wait", "TEXT", "memory, build_hold or routing; backed by live wait evidence; older rows also cargo_token"),
    ("cause", "TEXT", "missing_leave_hook or idle_with_waiter; older rows also missing_temp_root, retry_delayed or call_has_no_marker_hook"),
    ("action", "TEXT", "recorded, message_showrunner or message_pending (send retried; row stays once); older rows also created_session_temp_root or retry_marker"),
]

SSH_ATTEMPT_COLUMNS: list[Column] = [
    ("id", "TEXT PRIMARY KEY", "attempt identity"),
    ("src", "TEXT", "source file"),
    ("host", "TEXT", "recording host"),
    ("at", "TEXT", "record time"),
    ("call_id", "TEXT", "verify call identity"),
    ("target", "TEXT", "selected SSH target"),
    ("repo_identity", "TEXT", "normalized origin identity"),
    ("queued_at", "REAL", "original queue timestamp"),
    ("departed_at", "REAL", "SSH departure timestamp"),
    ("slot", "INTEGER", "reserved repository slot; older rows only"),
    ("outcome", "TEXT", "passed, failed, lost, or declined"),
    ("completion", "TEXT", "confirmed or missing completion evidence"),
    ("cleanup", "TEXT", "confirmed or unconfirmed cleanup evidence"),
    ("unresolved_count", "INTEGER", "remaining processes; NULL when unavailable"),
    ("evidence_at", "REAL", "ownership evidence timestamp"),
    *PLACEMENT_COLUMNS,
]

TABLES: dict[str, tuple[list[Column], str, str]] = {
    "gate_runs": (
        GATE_RUN_COLUMNS, "", "one row per test-affected or gate run",
    ),
    "gate_suites": (GATE_SUITE_COLUMNS, "PRIMARY KEY (run_id, suite)", "one row per gate suite"),
    "gate_modules": (
        GATE_MODULE_COLUMNS, "PRIMARY KEY (run_id, suite, module, attempt)", "one row per gate module attempt",
    ),
    "gate_tests": (
        GATE_TEST_COLUMNS,
        "PRIMARY KEY (run_id, suite, module, attempt, test)",
        "per-test rows of a gate module, kept only for tests that failed or took at least slow_test_s (config/test_times.conf)",
    ),
    "ssh_attempts": (SSH_ATTEMPT_COLUMNS, "", "SSH attempts, including retained capacity after completion"),
    "mac_idle": (MAC_IDLE_COLUMNS, "", "one Mac idle case per cause per verify call; actions keep the call as the test owner"),
    "hold_builds": (HOLD_BUILD_COLUMNS, "", "one row per build, hold and action: audit or stopped"),
    "hold_events": (HOLD_EVENT_COLUMNS, "", "one row per began or ended event; current holds come from coordination files"),
    "steps": (STEP_COLUMNS, "", "one row per step invoke.sh's run() ran: clippy, mend, doc, fmt, nextest, check, sweep"),
    "tests": (
        TEST_COLUMNS,
        "PRIMARY KEY (step_id, binary, test)",
        "nextest rows that failed, were retried, took over nextest_slow_test_s (config/test_times.conf), or hit SLOW",
    ),
    "calls": (
        CALL_COLUMNS,
        "",
        "one row per verify.sh call (its steps carry call_id), and per port-lint call that ran nothing",
    ),
    "ci_runs": (CI_RUN_COLUMNS, "PRIMARY KEY (run_id, attempt)", "GitHub Actions run attempts of hanallc/hana"),
    "ci_jobs": (CI_JOB_COLUMNS, "", "their jobs"),
    "ci_steps": (CI_STEP_COLUMNS, "PRIMARY KEY (job_id, number)", "the jobs' steps"),
    "samples": (SAMPLE_COLUMNS, "", "one 60 s machine memory sample; counters reset on reboot"),
    "sccache_samples": (SCCACHE_SAMPLE_COLUMNS, "", "one hourly sccache reading; counters reset on restart"),
    "memory_snapshots": (MEMORY_SNAPSHOT_COLUMNS, "", "slice and zram counters at a requested instant"),
}

GATE_TABLES = tuple(table for table in TABLES if table.startswith("gate_"))

VIEWS: dict[str, tuple[str, str]] = {
    "gate_module_reads": (
        "read lists per gate module attempt: config_reads, folder_scans, content_reads and used_reads; NULL means no record",
        """SELECT m.run_id, m.suite, m.module, m.attempt, m.config_reads,
       folders.value AS folder_scans, contents.value AS content_reads, used.value AS used_reads
FROM gate_modules AS m
LEFT JOIN gate_read_sets AS folders ON folders.id = m.folder_scans_set
LEFT JOIN gate_read_sets AS contents ON contents.id = m.content_reads_set
LEFT JOIN gate_read_sets AS used ON used.id = m.used_reads_set""",
    ),
    "logical_step_results": (
        "one final result per linked call and episode; older unlinked steps retain their identities",
        """SELECT * FROM steps WHERE coalesce(is_final_result, 1) = 1
AND (step_link IS NULL OR id = (
    SELECT final.id FROM steps AS final WHERE final.step_link = steps.step_link AND final.is_final_result = 1
    ORDER BY final.ended_at DESC, final.id DESC LIMIT 1))""",
    ),
    "holds": (
        "one interval per began row; ends when the next row of its key is ended; a next began or no later row leaves ended_at NULL; an ended row without a preceding began has began_at NULL; previous_at and next_at bound missing events; later_row is 1 when a later row exists; no row proves a hold is in force now",
        """WITH ordered AS (
SELECT *, LAG(event) OVER hold_order AS previous_event,
       LAG(at) OVER hold_order AS previous_at,
       LEAD(event) OVER hold_order AS next_event,
       LEAD(at) OVER hold_order AS next_at
FROM hold_events
WINDOW hold_order AS (PARTITION BY host, target, hold_key ORDER BY at, CASE event WHEN 'began' THEN 0 ELSE 1 END)
)
SELECT host, target, hold_key, holder, reason, until,
       CASE WHEN event = 'began' THEN at END AS began_at,
       CASE WHEN event = 'ended' THEN at WHEN next_event = 'ended' THEN next_at END AS ended_at,
       CASE WHEN next_event IS NOT NULL THEN 1 ELSE 0 END AS later_row,
       previous_at, next_at
FROM ordered WHERE event = 'began' OR (event = 'ended' AND previous_event IS NOT 'began')""",
    ),
    "step_days": (
        "per local day, host, repo, step and caller: runs, failed, total_s, avg_s, max_s, avg_build_s, max_peak_gib",
        f"""SELECT date(started_at, 'localtime') AS day, host, repo, step, caller,
       count(*) AS runs, sum({COUNTED_FAILURE}) AS failed,
       round(sum(duration_s), 1) AS total_s, round(avg(duration_s), 1) AS avg_s,
       round(max(duration_s), 1) AS max_s, round(avg(finished_s), 1) AS avg_build_s,
       round(max(peak_mem_bytes) / 1073741824.0, 2) AS max_peak_gib
FROM steps GROUP BY day, host, repo, step, caller""",
    ),
    "call_outcomes": (
        "calls per local day, host, repo, tool, verb and outcome: calls, wall_s, saved_s",
        """SELECT date(started_at, 'localtime') AS day, host, repo, tool, verb, outcome,
       count(*) AS calls, sum(wall_s) AS wall_s, sum(saved_s) AS saved_s
FROM calls GROUP BY day, host, repo, tool, verb, outcome""",
    ),
    "call_times": (
        "elapsed call time and total linked step time per call",
        """SELECT c.id, c.tool, c.command, c.worktree_name, c.started_at, c.wall_s, c.outcome, c.saved_s, c.mac, c.target,
       round(unixepoch(c.ended_at, 'subsec') - unixepoch(c.started_at, 'subsec'), 3) AS call_s,
       (SELECT round(sum(coalesce(s.duration_s, 0)), 3) FROM steps s WHERE s.call_id = c.id) AS linked_step_s
FROM calls c""",
    ),
    "slow_tests": (
        "tests over 1 s or reported SLOW, per repo and test: runs, avg_s, max_s, slow_runs, last_at",
        """SELECT repo, binary, test, count(*) AS runs, round(avg(duration_s), 2) AS avg_s,
       round(max(duration_s), 2) AS max_s, sum(slow) AS slow_runs, max(started_at) AS last_at
FROM tests WHERE duration_s > 1 OR slow GROUP BY repo, binary, test""",
    ),
    "flaky_tests": (
        "tests that were retried, or both passed and failed: runs, flaky, retried, passed, failed, last_at",
        """SELECT repo, binary, test, count(*) AS runs, sum(status = 'flaky') AS flaky,
       sum(attempts > 1) AS retried, sum(status IN ('passed', 'flaky')) AS passed,
       sum(status IN ('failed', 'timed_out')) AS failed, max(started_at) AS last_at
FROM tests GROUP BY repo, binary, test
HAVING retried > 0 OR (passed > 0 AND failed > 0)""",
    ),
    "failures": (
        "failed steps, newest last: local time, where, step, caller, status, errors, tests_failed, log (absolute), argv",
        f"""SELECT datetime(started_at, 'localtime') AS at, host, repo, worktree_name, branch, step, caller,
       status, errors, tests_failed,
       CASE WHEN log IS NULL THEN NULL ELSE (SELECT value FROM meta WHERE key = 'root') || '/' || log END AS log,
       argv, id
FROM steps WHERE {COUNTED_FAILURE}""",
    ),
    "ci_job_days": (
        "CI jobs per local day, workflow and job name: jobs, failed, avg_s, max_s, avg_queue_s, max_queue_s",
        """SELECT date(r.started_at, 'localtime') AS day, j.workflow, j.name, count(*) AS jobs,
       sum(j.conclusion = 'failure') AS failed, round(avg(j.duration_s)) AS avg_s, max(j.duration_s) AS max_s,
       round(avg(j.queued_s)) AS avg_queue_s, max(j.queued_s) AS max_queue_s
FROM ci_jobs AS j JOIN ci_runs AS r ON j.run_id = r.run_id AND j.attempt = r.attempt
WHERE j.run_state != 'carried_over' GROUP BY day, j.workflow, j.name""",
    ),
}


def index_path() -> Path:
    """Return the current schema path in the build log root."""
    return index_path_in(store.root())


def index_path_in(root: Path) -> Path:
    """Name the index by its schema SQL and version within the selected root."""
    schema = json.dumps((SCHEMA_VERSION, schema_statements()), separators=(",", ":"))
    digest = hashlib.sha256(schema.encode("utf-8")).hexdigest()
    return root / f"{INDEX_PREFIX}-{digest}{INDEX_SUFFIX}"


def read_only_path_uri(path: Path) -> str:
    """Return a read-only SQLite URI for the selected index."""
    return f"file:{quote(str(path))}?mode=ro"


@dataclass(frozen=True)
class NoCompleteGateIndex:
    """No complete index has compatible gate tables."""


def complete_gate_index_in(root: Path) -> Path | NoCompleteGateIndex:
    """Prefer the current index, then the newest complete index with these gate tables."""
    expected = {statement.split()[2]: {statement} for statement in schema_statements()
                if statement.startswith("CREATE TABLE ") and statement.split()[2] in GATE_TABLES}
    # Timing reports can use the previous schema during the rebuild.
    modules_sql, = expected["gate_modules"]
    expected["gate_modules"].add(modules_sql.replace(", used_reads_set INTEGER", ""))
    return _complete_index_in(root, expected)


def _complete_index_in(root: Path, expected: Mapping[str, set[str]]) -> Path | NoCompleteGateIndex:
    """Prefer the current index, then the newest complete one. Each expected table must have one of its SQL forms."""
    current = index_path_in(root)
    paths = tuple(root.glob(f"{INDEX_PREFIX}-*{INDEX_SUFFIX}"))
    if not paths:
        return NoCompleteGateIndex()
    candidates: list[tuple[float, Path]] = []
    read_wait = conf.read("buildlog").number("index_read_wait_seconds")
    for path in paths:
        try:
            connection = sqlite3.connect(read_only_path_uri(path), uri=True, timeout=read_wait)
            try:
                completed = cast(tuple[str] | None, connection.execute(
                    "SELECT value FROM meta WHERE key = 'updated_at'"
                ).fetchone())
                tables = dict(cast(list[tuple[str, str]], connection.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
                ).fetchall()))
                if completed is None or any(tables.get(name) not in choices for name, choices in expected.items()):
                    continue
                completed_at = float(completed[0])
                if path == current:
                    return path
                candidates.append((completed_at, path))
            finally:
                connection.close()
        except (sqlite3.Error, ValueError):
            continue
    return max(candidates)[1] if candidates else NoCompleteGateIndex()


class IndexNotReady(sqlite3.OperationalError):
    """No complete index can answer a reader."""

    def __init__(self) -> None:
        super().__init__("The build log index is not ready. The hourly service makes it.")


def read_path_in(root: Path) -> Path:
    """Return the current index. While it is missing, return the newest older complete index, if one exists."""
    current = index_path_in(root)
    if current.exists():
        return current
    older = _complete_index_in(root, {})
    return current if isinstance(older, NoCompleteGateIndex) else older


def read_only_uri(root: Path) -> str:
    return read_only_path_uri(read_path_in(root))


def _file_identity(path: Path) -> tuple[int, int] | None:
    """Return the device and inode of a file, or None while it is missing."""
    try:
        found = path.stat()
    except FileNotFoundError:
        return None
    return found.st_dev, found.st_ino


def open_selected(select: Callable[[], Path]) -> sqlite3.Connection:
    """Open the selected index. A new index can replace it during the open, so select again then.

    SQLite opens the write-ahead log by its name at the first read. That read is here, before the last check of
    the file, so a replacement before it cannot join an old file with the log of the new one.
    """
    missing: Path | None = None
    while True:
        path = select()
        before = _file_identity(path)
        if before is None and path != missing:
            missing = path
            continue
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(read_only_path_uri(path), uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
            connection.execute("PRAGMA schema_version").close()
        except sqlite3.Error:
            if connection is not None:
                connection.close()
            if _file_identity(path) == before:
                raise
            continue
        if _file_identity(path) == before:
            return connection
        connection.close()


@contextmanager
def update_lock_in(root: Path) -> Generator[None]:
    lock = root / LOCK_NAME
    lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def schema_statements() -> list[str]:
    """Return the schema SQL that determines the index file name."""
    statements = list(BOOKKEEPING_TABLES.values())
    for table, (columns, key, _) in TABLES.items():
        body = [f"{name} {kind}" for name, kind, _ in columns]
        if key:
            body.append(key)
        statements.append(f"CREATE TABLE {table} ({', '.join(body)})")
        statements.append(f"CREATE INDEX {table}_src ON {table} (src)")
    statements.append("CREATE INDEX hold_events_key_at ON hold_events (host, target, hold_key, at, event)")
    statements.append("CREATE INDEX hold_events_target_at ON hold_events (target, at)")
    statements.append("CREATE INDEX steps_started ON steps (started_at)")
    statements.append("CREATE INDEX steps_host_started ON steps (host, started_at)")
    statements.append("CREATE INDEX steps_tree ON steps (worktree, step, tree_key)")
    statements.append("CREATE INDEX steps_call ON steps (call_id)")
    statements.append("CREATE INDEX ssh_attempts_call ON ssh_attempts (call_id)")
    statements.append("CREATE INDEX gate_runs_started ON gate_runs (started_at)")
    statements.append("CREATE INDEX gate_suites_suite ON gate_suites (suite, started_at)")
    statements.append("CREATE INDEX gate_modules_key ON gate_modules (suite, module, started_at)")
    statements.append("CREATE INDEX gate_tests_key ON gate_tests (suite, module, test, started_at)")
    statements.append("CREATE INDEX calls_started ON calls (started_at, id)")
    statements.append("CREATE INDEX ci_jobs_run ON ci_jobs (run_id, attempt)")
    statements.append("CREATE INDEX samples_host_at ON samples (host, at)")
    statements.append("CREATE INDEX sccache_samples_host_at ON sccache_samples (host, at)")
    statements.append("CREATE INDEX memory_snapshots_at ON memory_snapshots (at)")
    for view, (_, select) in VIEWS.items():
        statements.append(f"CREATE VIEW {view} AS {select}")
    statements.extend(COST_INDEXES)
    return statements


def create_schema(connection: sqlite3.Connection) -> None:
    for statement in schema_statements():
        _ = connection.execute(statement)
    _ = connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def remove_index(path: Path) -> None:
    """Remove the SQLite sidecars before the index file."""
    _remove_sidecars(path)
    path.unlink(missing_ok=True)


def _remove_sidecars(path: Path) -> None:
    for suffix in INDEX_SIDECAR_SUFFIXES:
        Path(str(path) + suffix).unlink(missing_ok=True)


def _restore_indexes(connection: sqlite3.Connection, statements: Sequence[str]) -> None:
    indexes = {row[0] for row in cast(list[tuple[str]], connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'"
    ).fetchall())}
    for statement in statements:
        if statement.startswith("CREATE INDEX") and statement.split(" ON ", 1)[0].split()[-1] not in indexes:
            connection.execute(statement).close()


def _set_journal(connection: sqlite3.Connection, wanted: str) -> None:
    mode = cast(tuple[str], connection.execute(f"PRAGMA journal_mode = {wanted}").fetchone())[0]
    if mode != wanted:
        connection.close()
        raise sqlite3.OperationalError(f"Cannot set the {wanted} journal mode: {mode}")


def open_for_update(path: Path, *, staging: bool = False) -> sqlite3.Connection:
    """Open the schema, rebuild invalid tables, and restore missing indexes.

    A staging file has no journal. A stopped build discards the file, so it needs no way back.
    """
    connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    version = cast(tuple[int], connection.execute("PRAGMA user_version").fetchone())[0]
    tables = {row[0] for row in cast(list[tuple[str]], connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall())}
    rebuild = version != SCHEMA_VERSION or not (set(TABLES) | set(BOOKKEEPING_TABLES)).issubset(tables)
    if rebuild:
        connection.close()
        remove_index(path)
        connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    # WAL spill takes no exclusive database lock, so readers do not wait.
    _set_journal(connection, "off" if staging else "wal")
    if staging:
        connection.execute("PRAGMA synchronous = OFF").close()
    if rebuild:
        _ = connection.execute("BEGIN IMMEDIATE")
        create_schema(connection)
        _ = connection.execute("COMMIT")
    _restore_indexes(connection, (*schema_statements(), *UNHASHED_INDEXES))
    spill_pages = conf.read("buildlog").whole("index_spill_pages")
    connection.execute(f"PRAGMA cache_spill = {spill_pages}").close()
    # SQLite reads the flag through 8 bits; ON enables spill and keeps the threshold.
    connection.execute("PRAGMA cache_spill = ON").close()
    _ = connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return connection


def elapsed_seconds(start: object, end: object) -> float | None:
    if not isinstance(start, str) or not isinstance(end, str) or not start or not end:
        return None
    try:
        first = datetime.fromisoformat(start.replace("Z", "+00:00"))
        last = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (last - first).total_seconds()


def seconds_between(start: object, end: object) -> float | None:
    elapsed = elapsed_seconds(start, end)
    return round(elapsed, 3) if elapsed is not None else None


def call_wait_and_run(call_s: object, linked_step_s: object) -> tuple[float | None, float | None]:
    """Return the wait and run in seconds from the indexed call and step times."""
    if not isinstance(linked_step_s, int | float):
        return None, None
    if not isinstance(call_s, int | float):
        return None, float(linked_step_s)
    if linked_step_s > call_s:
        return None, None
    return round(call_s - linked_step_s, 3), float(linked_step_s)


def epoch_microseconds(value: object) -> int | None:
    """Normalize a recorded UTC timestamp once at the SQLite boundary."""
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    elapsed = instant - datetime(1970, 1, 1, tzinfo=UTC)
    return (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds


def folder_name(path: object) -> str | None:
    return Path(path).name if isinstance(path, str) and path else None


def insert(connection: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    names = list(row)
    marks = ", ".join("?" for _ in names)
    _ = connection.execute(
        f"INSERT OR REPLACE INTO {table} ({', '.join(names)}) VALUES ({marks})", [row[name] for name in names]
    )


def read_set_id(connection: sqlite3.Connection, value: str | None) -> int | None:
    """Return the id of a read-set JSON value, and keep a new value once."""
    if value is None:
        return None
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    _ = connection.execute("INSERT OR IGNORE INTO gate_read_sets (digest, value) VALUES (?, ?)", (digest, value))
    row = cast(tuple[int], connection.execute("SELECT id FROM gate_read_sets WHERE digest = ?", (digest,)).fetchone())
    return row[0]


type ReadSetStamp = tuple[int, int, int, int, int]
type VerifiedReadSets = dict[Path, tuple[ReadSetStamp, int]]


def read_set_stamp(path: Path) -> ReadSetStamp:
    status = path.stat()
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def module_read_set_id(connection: sqlite3.Connection, module: Mapping[str, object], host_folder: Path,
                       field: ReadSetField, verified_read_sets: VerifiedReadSets) -> int | None:
    """Index the inline list or the sidecar that its digest names."""
    from scripts.test_times.gate_record import READ_SET_DIGEST, kept_read_set_text, read_set_path, read_set_text

    if field in module:
        try:
            listed = read_set_text(field, module[field])
        except ValueError:
            if field != "used_reads":
                raise
            return None
        return read_set_id(connection, listed)
    digest = module.get(field + "_set")
    if not isinstance(digest, str) or not READ_SET_DIGEST.fullmatch(digest):
        return None
    # Used reads require a valid sidecar for this record, even if the index has the same digest.
    if field != "used_reads":
        known = cast(tuple[int] | None, connection.execute(
            "SELECT id FROM gate_read_sets WHERE digest = ?", (bytes.fromhex(digest),)).fetchone())
        if known is not None:
            return known[0]
        return read_set_id(connection, kept_read_set_text(host_folder, field, digest))
    path = read_set_path(host_folder, digest)
    try:
        stamp = read_set_stamp(path)
        cached = verified_read_sets.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        set_id = read_set_id(connection, kept_read_set_text(host_folder, field, digest))
        if set_id is not None and read_set_stamp(path) == stamp:
            verified_read_sets[path] = stamp, set_id
    except OSError:
        return None
    return set_id


def pick(record: dict[str, object], columns: list[Column]) -> dict[str, object]:
    row: dict[str, object] = {}
    for name, _, _ in columns:
        value = record.get(name)
        row[name] = json.dumps(value) if isinstance(value, list | dict) else value
    return row


def entries(record: dict[str, object], field: str) -> list[dict[str, object]]:
    """Return the dictionary entries of a list field."""
    value = record.get(field)
    if not isinstance(value, list):
        return []
    return [cast(dict[str, object], item) for item in cast(list[object], value) if isinstance(item, dict)]


@dataclass(frozen=True)
class CargoBuildKey:
    base: str
    items: tuple[str, ...]


@dataclass(frozen=True)
class NonCargoBuild:
    pass


def build_keys(argv: list[str]) -> CargoBuildKey | NonCargoBuild:
    """The cargo build inputs, excluding test filters and execution-only options."""
    words = parse.command_words(argv)
    if not words or PurePath(words[0]).name != "cargo":
        return NonCargoBuild()
    position = 1
    if position < len(words) and words[position].startswith("+"):
        position += 1
    if position >= len(words) or words[position].startswith("-"):
        return NonCargoBuild()
    command = words[position]
    position += 1
    if command == "nextest" and position < len(words) and words[position] == "run":
        command = "test"
        position += 1
    value_options = {
        "--profile": "profile", "--cargo-profile": "profile", "--target": "target",
        "-p": "packages", "--package": "packages", "--exclude": "exclude",
        "-F": "features", "--features": "features",
        "--bin": "--bin", "--test": "--test", "--example": "--example", "--bench": "--bench",
    }
    item_flags = {"--lib", "--bins", "--tests", "--examples", "--benches", "--all-targets", "--doc"}
    base_flags = {"--workspace", "--all", "--release", "--all-features", "--no-default-features"}
    ignored_values = {
        "-E", "--filter-expr", "--test-threads", "--retries", "-j", "--jobs", "--message-format",
        "--manifest-path", "--target-dir", "--config", "--color", "--failure-output", "--success-output",
        "--status-level", "--final-status-level",
    }
    values: dict[str, list[str]] = {}
    flags: set[str] = set()
    items: set[str] = set()
    while position < len(words):
        word = words[position]
        position += 1
        if word == "--":
            break
        name, equals, value = word.partition("=")
        if not equals and word[:2] in ("-p", "-F") and len(word) > 2:
            name, value, equals = word[:2], word[2:], "="
        if name in ignored_values:
            if not equals:
                position += 1
            continue
        if name in value_options:
            if not equals:
                if position >= len(words):
                    continue
                value = words[position]
                position += 1
            key = value_options[name]
            if key.startswith("--"):
                items.add(f"{key} {value}")
            else:
                values.setdefault(key, []).extend(value.replace(",", " ").split() if key == "features" else [value])
        elif word in item_flags:
            items.add(word)
        elif word in base_flags:
            flags.add(word)
    base = {
        "command": command,
        "profile": values.get("profile", ["release" if "--release" in flags else "test" if command == "test" else "dev"])[-1],
        "target": sorted(set(values.get("target", []))),
        "workspace": bool(flags & {"--workspace", "--all"}),
        "packages": sorted(set(values.get("packages", []))),
        "exclude": sorted(set(values.get("exclude", []))),
        "features": sorted(set(values.get("features", []))),
        "all_features": "--all-features" in flags,
        "no_default_features": "--no-default-features" in flags,
    }
    return CargoBuildKey(json.dumps(base, sort_keys=True, separators=(",", ":")), tuple(sorted(items)))


def _is_string_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in cast(list[object], value))


def add_step(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    argv = record.get("argv")
    charge = record.get("test_phase_charge")
    charge_bytes = cast(dict[str, object], charge).get("bytes") if isinstance(charge, dict) else None
    charge_bytes = charge_bytes if type(charge_bytes) is int else None
    target_dir = record.get("target_dir") or store.UNKNOWN_IDENTITY
    folder = target_dir if isinstance(target_dir, str) and Path(target_dir).is_absolute() else None
    target_directory, build_directory = record.get("target_directory"), record.get("build_directory")
    if not target_directory or not build_directory:
        target_directory = build_directory = store.UNKNOWN_IDENTITY
    checkout = record.get("worktree") or record.get("cwd")
    key = build_keys(argv) if _is_string_list(argv) else NonCargoBuild()
    record = {
        **record,
        "src": src,
        "test_phase_charge_bytes": charge_bytes,
        "started_at_us": epoch_microseconds(record.get("started_at")),
        "repo": folder_name(record.get("repo_path")),
        "worktree_name": folder_name(record.get("worktree")),
        "target_dir": target_dir or store.UNKNOWN_IDENTITY,
        "target_directory": target_directory,
        "build_directory": build_directory,
        "repo_identity": record.get("repo_identity") or store.UNKNOWN_IDENTITY,
        "identity_derived": 0,
        "target_folder": folder,
        "build_history_group": ("folder:" + folder if folder else
                                "legacy:" + str(checkout) if checkout and target_dir in ("unknown", "unset") else None),
        "build_base": key.base if isinstance(key, CargoBuildKey) else None,
        "build_items": list(key.items) if isinstance(key, CargoBuildKey) else None,
    }
    insert(connection, "steps", pick(record, STEP_COLUMNS))
    _ = connection.execute("DELETE FROM tests WHERE step_id = ?", (record.get("id"),))
    for row in entries(record, "tests"):
        insert(
            connection,
            "tests",
            pick(
                {
                    **row,
                    "step_id": record.get("id"),
                    "src": src,
                    "host": record.get("host"),
                    "started_at": record.get("started_at"),
                    "repo": record.get("repo"),
                    "branch": record.get("branch"),
                },
                TEST_COLUMNS,
            ),
        )


class NextestGpuClass(StrEnum):
    GPU = "gpu"
    NO_GPU = "no-gpu"
    UNKNOWN = "unknown"


def nextest_gpu_class(connection: sqlite3.Connection, step_id: str,
                      proof: Mapping[tuple[str, str], NextestGpuClass]) -> NextestGpuClass:
    """Classify a step with proof keyed by nextest binary ID and test name."""
    step = cast(tuple[object, object, object, object] | None, connection.execute(
        "SELECT observed_tests, tests_run, argv, status FROM steps WHERE id = ? AND step = 'nextest'", (step_id,),
    ).fetchone())
    if step is None:
        return NextestGpuClass.UNKNOWN
    saved, ran, argv_json, status = step
    if status != 0 or not isinstance(saved, str):
        return NextestGpuClass.UNKNOWN
    try:
        if isinstance(argv_json, str):
            argv = cast(object, json.loads(argv_json))
            if not _is_string_list(argv) or not parse.nextest_status_is_trusted(argv, {}):
                return NextestGpuClass.UNKNOWN
        observed = cast(object, json.loads(saved))
    except (ValueError, RecursionError):
        return NextestGpuClass.UNKNOWN
    if not isinstance(observed, dict):
        return NextestGpuClass.UNKNOWN
    fields = cast(dict[str, object], observed)
    by_binary = fields.get("by_binary")
    if fields.get("complete") is not True or not isinstance(by_binary, dict):
        return NextestGpuClass.UNKNOWN
    names: list[tuple[str, str]] = []
    for binary, tests in cast(dict[str, object], by_binary).items():
        if not _is_string_list(tests):
            return NextestGpuClass.UNKNOWN
        names.extend((binary, test) for test in tests)
    if len(names) != ran or len(set(names)) != len(names):
        return NextestGpuClass.UNKNOWN
    classes = {proof.get(name, NextestGpuClass.UNKNOWN) for name in names}
    if NextestGpuClass.GPU in classes:
        return NextestGpuClass.GPU
    if classes == {NextestGpuClass.NO_GPU}:
        return NextestGpuClass.NO_GPU
    return NextestGpuClass.UNKNOWN


def add_gate_run(connection: sqlite3.Connection, record: dict[str, object], src: str, host_folder: Path,
                 verified_read_sets: VerifiedReadSets) -> None:
    """Replace a gate run and all its suite, module, and test rows."""
    from scripts.test_times.gate_record import TYPE_CHECK_JOB, RecordedConfigReads, config_read_record

    run_id = record.get("id")
    for table in GATE_TABLES[1:]:
        _ = connection.execute(f"DELETE FROM {table} WHERE run_id = ?", (run_id,))
    module_rows = entries(record, "modules")
    module_keys: set[tuple[str, str]] = set()
    for module in module_rows:
        suite, name = module.get("suite"), module.get("module")
        if not isinstance(suite, str) or not isinstance(name, str):
            continue
        key = (suite, name)
        if key != TYPE_CHECK_JOB:
            module_keys.add(key)
    insert(connection, "gate_runs", pick({
        "step": "",
        **record,
        "src": src,
        "modules_run": len(module_keys),
    }, GATE_RUN_COLUMNS))
    parent: GateChildContext = {
        "run_id": run_id,
        "src": src,
        "host": record.get("host"),
        "started_at": record.get("started_at"),
    }
    for suite_row in entries(record, "suites"):
        insert(connection, "gate_suites", pick({**suite_row, **parent}, GATE_SUITE_COLUMNS))
    for module in module_rows:
        configs = config_read_record(module.get("config_reads"))
        config_reads = json.dumps(sorted(configs.stems)) if isinstance(configs, RecordedConfigReads) else None
        insert(connection, "gate_modules", pick({**module, **parent,
                                                "module_started_at": module.get("started_at"),
                                                "module_ended_at": module.get("ended_at"),
                                                "config_reads": config_reads,
                                                "folder_scans_set": module_read_set_id(
                                                    connection, module, host_folder, "folder_scans", verified_read_sets),
                                                "content_reads_set": module_read_set_id(
                                                    connection, module, host_folder, "content_reads", verified_read_sets),
                                                "used_reads_set": module_read_set_id(
                                                    connection, module, host_folder, "used_reads", verified_read_sets)},
                                                GATE_MODULE_COLUMNS))
        owner: GateTestOwner = {
            **parent,
            "suite": module.get("suite"),
            "module": module.get("module"),
            "attempt": module.get("attempt"),
        }
        for test in entries(module, "tests"):
            insert(connection, "gate_tests", pick({
                **test,
                **owner,
                "duration_s": test.get("s"),
            }, GATE_TEST_COLUMNS))


def add_call(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    record = {
        **record,
        "token_wait_s": record.get("token_wait_s", 0),
        "src": src,
        "repo": folder_name(record.get("repo_path")),
        "worktree_name": folder_name(record.get("worktree")),
    }
    insert(connection, "calls", pick(record, CALL_COLUMNS))


def add_sample(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    insert(connection, "samples", pick({**record, "src": src}, SAMPLE_COLUMNS))


def add_sccache_sample(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    insert(connection, "sccache_samples", pick({**record, "src": src}, SCCACHE_SAMPLE_COLUMNS))


def add_memory_snapshot(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    insert(connection, "memory_snapshots", pick({**record, "src": src}, MEMORY_SNAPSHOT_COLUMNS))


def add_ci_run(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    jobs = record.get("jobs")
    job_list = cast(list[object], jobs) if isinstance(jobs, list) else []
    run = {
        **record,
        "src": src,
        "duration_s": seconds_between(record.get("started_at"), record.get("updated_at")),
        "jobs": len(job_list),
    }
    insert(connection, "ci_runs", pick(run, CI_RUN_COLUMNS))
    for item in job_list:
        if not isinstance(item, dict):
            continue
        job = cast(dict[str, object], item)
        labels = job.get("labels")
        label_text = ",".join(str(label) for label in cast(list[object], labels)) if isinstance(labels, list) else None
        attempt = record.get("attempt")
        # On a re-run, GitHub copies each finished job under a new job_id, with
        # created_at at the re-run and started_at/completed_at from the earlier attempt.
        queue_elapsed = elapsed_seconds(job.get("created_at"), job.get("started_at"))
        carried_over = isinstance(attempt, int) and attempt > 1 and queue_elapsed is not None and queue_elapsed < 0
        if carried_over:
            run_state = JobRunState.CARRIED_OVER
        elif job.get("conclusion") == "skipped":
            run_state = JobRunState.SKIPPED
        else:
            run_state = JobRunState.RAN
        job_row = {
            **job,
            "src": src,
            "run_id": record.get("run_id"),
            "attempt": record.get("attempt"),
            "workflow": record.get("workflow"),
            "branch": record.get("branch"),
            "run_state": run_state,
            "labels": label_text,
        }
        if run_state is JobRunState.RAN:
            job_row["duration_s"] = seconds_between(job.get("started_at"), job.get("completed_at"))
            if queue_elapsed is not None and queue_elapsed >= 0:
                job_row["queued_s"] = round(queue_elapsed, 3)
        insert(connection, "ci_jobs", pick(job_row, CI_JOB_COLUMNS))
        for ci_step in entries(job, "steps"):
            step_row = {
                **ci_step,
                "job_id": job.get("job_id"),
                "src": src,
                "run_id": record.get("run_id"),
                "duration_s": seconds_between(ci_step.get("started_at"), ci_step.get("completed_at")),
            }
            insert(connection, "ci_steps", pick(step_row, CI_STEP_COLUMNS))


def add_hold_event(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    insert(connection, "hold_events", pick({**record, "src": src}, HOLD_EVENT_COLUMNS))


def add_hold_build(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    insert(connection, "hold_builds", pick({"action": "audit", **record, "src": src}, HOLD_BUILD_COLUMNS))


def add_mac_idle(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    insert(connection, "mac_idle", pick({**record, "src": src}, MAC_IDLE_COLUMNS))


def add_ssh_attempt(connection: sqlite3.Connection, record: dict[str, object], src: str) -> None:
    insert(connection, "ssh_attempts", pick({**record, "src": src}, SSH_ATTEMPT_COLUMNS))


ADDERS = {"gate_run": add_gate_run, "ssh_attempt": add_ssh_attempt, "mac_idle": add_mac_idle, "hold_build": add_hold_build, "hold_event": add_hold_event, "step": add_step, "call": add_call, "ci_run": add_ci_run, "sample": add_sample,
          "memory_snapshot": add_memory_snapshot, "sccache_sample": add_sccache_sample}


def forget(connection: sqlite3.Connection, src: str) -> None:
    for table in TABLES:
        _ = connection.execute(f"DELETE FROM {table} WHERE src = ?", (src,))
    _ = connection.execute("DELETE FROM files WHERE path = ?", (src,))


def marks(handle: BinaryIO, offset: int) -> str:
    """The first MARK_BYTES of the file and the last before offset, which an append leaves alone."""
    _ = handle.seek(0)
    head = handle.read(min(offset, MARK_BYTES))
    start = max(0, offset - MARK_BYTES)
    _ = handle.seek(start)
    return head.hex() + ":" + handle.read(offset - start).hex()


def read_file(connection: sqlite3.Connection, path: Path, src: str, known: tuple[int, str] | None,
              touched_calls: set[str], verified_read_sets: VerifiedReadSets | None = None) -> int:
    """Index the complete lines past the stored offset; returns the lines read."""
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        offset = 0
        if known is not None:
            offset, stored = known
            if offset > size or marks(handle, offset) != stored:
                forget(connection, src)
                offset = 0
        if offset == size and known is not None:
            return 0
        _ = handle.seek(offset)
        # One line at a time, so a full read does not hold a whole month file in memory.
        new_offset = offset
        lines = 0
        if verified_read_sets is None:
            verified_read_sets = {}
        host_folder = path.parent
        for raw in handle:
            if not raw.endswith(b"\n") or new_offset + len(raw) > size:
                break
            new_offset += len(raw)
            lines += read_line(connection, raw, src, touched_calls, host_folder, verified_read_sets)
        stored = marks(handle, new_offset)
    _ = connection.execute(
        "INSERT OR REPLACE INTO files (path, offset, marks) VALUES (?, ?, ?)", (src, new_offset, stored)
    )
    return lines


def read_line(connection: sqlite3.Connection, raw: bytes, src: str, touched_calls: set[str],
              host_folder: Path, verified_read_sets: VerifiedReadSets) -> int:
    """Index one complete JSON line; returns 1 when it adds a record."""
    if not raw.strip():
        return 0
    try:
        record = cast(object, json.loads(raw))
    except ValueError:
        return 0
    if not isinstance(record, dict):
        return 0
    typed = cast(dict[str, object], record)
    if typed.get("kind") in ("step", "call"):
        for old, new in FORMER_FIELDS:
            if old in typed:
                _ = typed.setdefault(new, typed[old])
    adder = ADDERS.get(str(typed.get("kind")))
    if adder is None:
        return 0
    if adder is add_gate_run:
        add_gate_run(connection, typed, src, host_folder, verified_read_sets)
    else:
        cast(Callable[[sqlite3.Connection, dict[str, object], str], None], adder)(connection, typed, src)
    kind = typed.get("kind")
    if kind in ("step", "call", "ssh_attempt"):
        call_id = typed.get("id" if kind == "call" else "call_id")
        if isinstance(call_id, str) and call_id:
            touched_calls.add(call_id)
    return 1


def cleanup_unused_indexes(root: Path, current: Path) -> None:
    """Remove every other index, its sidecars and its build files once the current index is complete.

    A file removed between a peer's stat and open costs that peer one rebuild.
    """
    for path in root.iterdir():
        if path == current or path.name.startswith(current.name + BUILD_LOCK_SUFFIX):
            continue
        name = path.name.removesuffix(BUILD_LOCK_SUFFIX)
        for suffix in INDEX_SIDECAR_SUFFIXES:
            if name.endswith(suffix):
                name = name.removesuffix(suffix)
                break
        if name == current.name + STAGING_SUFFIX:
            # `reindex` builds this file while updates continue in the current index.
            _remove_stopped_build(path.with_name(name))
        elif name != current.name and INDEX_PATTERN.fullmatch(name.removesuffix(STAGING_SUFFIX)):
            if path.name.endswith(BUILD_LOCK_SUFFIX):
                path.unlink(missing_ok=True)
            else:
                remove_index(path.with_name(name))


def resolve_mac_repositories(connection: sqlite3.Connection, touched_calls: set[str]) -> None:
    """Recompute derived step identities only for calls with new identity evidence."""
    _ = connection.execute("""
        UPDATE steps INDEXED BY steps_call
        SET repo_identity = COALESCE(
            (SELECT s.repo_identity FROM steps s INDEXED BY steps_call
             WHERE s.call_id = steps.call_id AND s.repo_identity != :unknown
               AND s.identity_derived = 0
               AND s.repo_path = (SELECT repo_path FROM calls WHERE id = steps.call_id)
             ORDER BY s.started_at DESC, s.id DESC LIMIT 1),
            (SELECT a.repo_identity FROM ssh_attempts a
             WHERE a.call_id = steps.call_id AND a.repo_identity != :unknown
             ORDER BY a.at DESC, a.id DESC LIMIT 1),
            repo_identity),
            identity_derived = 1
        WHERE call_id IN (SELECT value FROM json_each(:call_ids))
          AND (repo_identity = :unknown OR identity_derived = 1)
    """, {"unknown": store.UNKNOWN_IDENTITY, "call_ids": json.dumps(sorted(touched_calls))})


def _remove_unfinished_builds(root: Path, current: Path) -> None:
    """Remove the file of each stopped build of another schema. A live build holds its lock and keeps its file."""
    for staging in root.glob(f"{INDEX_PREFIX}-*{INDEX_SUFFIX}{STAGING_SUFFIX}"):
        if staging.name.removesuffix(STAGING_SUFFIX) != current.name:
            _remove_stopped_build(staging)


def _remove_stopped_build(staging: Path) -> None:
    """Remove a staging file, unless a live build holds its lock."""
    # The lock file stays for a build that waits for it. The next complete update removes one of another schema.
    lock = staging.with_name(staging.name.removesuffix(STAGING_SUFFIX) + BUILD_LOCK_SUFFIX)
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = os.fstat(descriptor)
        # A build can end and remove the lock file before the lock here. Then another build can hold a new one.
        if _file_identity(lock) == (held.st_dev, held.st_ino):
            remove_index(staging)
    except BlockingIOError:
        return
    finally:
        os.close(descriptor)


def _sync_folder(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def _build_lock(current: Path) -> Generator[Path]:
    """Hold the lock of the one build of this index file."""
    lock = current.with_name(current.name + BUILD_LOCK_SUFFIX)
    while True:
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            held = os.fstat(descriptor)
            # A build that ended can remove the file while this caller waits. A removed file locks nothing.
            if _file_identity(lock) == (held.st_dev, held.st_ino):
                yield lock
                return
        finally:
            os.close(descriptor)


@contextmanager
def _staged_index(root: Path, current: Path) -> Generator[tuple[Path, int]]:
    """Build a complete index in the staging file, under its build lock; yields the file and the lines read.

    The staging file has no write-ahead log, so the build needs no more disk than the new index.
    The file is on the disk before the caller moves it. A stopped build starts again from the first line.
    """
    staging = current.with_name(current.name + STAGING_SUFFIX)
    remove_index(staging)
    _remove_unfinished_builds(root, current)
    try:
        lines = 0
        with closing(open_for_update(staging, staging=True)) as connection:
            touched_calls: set[str] = set()
            verified_read_sets: VerifiedReadSets = {}
            for path in sorted(root.glob("*/*.jsonl")):
                _ = connection.execute("BEGIN IMMEDIATE")
                lines += read_file(connection, path, path.relative_to(root).as_posix(), None, touched_calls,
                                   verified_read_sets)
                _ = connection.execute("COMMIT")
            _ = connection.execute("BEGIN IMMEDIATE")
            if touched_calls:
                resolve_mac_repositories(connection, touched_calls)
            _ = connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('root', ?)", (str(root),))
            _ = connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('updated_at', ?)",
                                   (str(time.time()),))
            _ = connection.execute("COMMIT")
            # Readers open the new file in the mode of each later update.
            _set_journal(connection, "wal")
        _remove_sidecars(staging)
        with staging.open("rb") as built:
            os.fsync(built.fileno())
        yield staging, lines
    except BaseException:
        remove_index(staging)
        raise


def build_missing_in(root: Path, current: Path) -> int:
    """Build a missing index in a staging file, then move it in complete; returns the lines read.

    The build holds only its own lock, so updates of another schema never wait for it.
    No reader opens the file before its last line is in and its completion time is set.
    """
    if current.exists():
        return 0
    with _build_lock(current) as lock:
        if current.exists():
            return 0
        with _staged_index(root, current) as (staging, lines):
            os.replace(staging, current)
            _sync_folder(root)
        # A waiter on this lock finds the index; a later caller finds it before the lock.
        lock.unlink()
        return lines


def update() -> int:
    """Bring the index up to date with the JSON lines, and build a missing one; returns the lines read.

    A reader of the live index of natedev calls `reader_update` or `refresh`, which build none there.
    """
    return update_in(store.root())


def reader_builds(root: Path) -> bool:
    """The hourly service of natedev builds its live index. A reader builds each other index."""
    return root != store.live_root() or store.host_name() != "natedev"


def reader_update(root: Path) -> bool:
    """Update the current index for a reader, and build it where readers build. Return whether it exists."""
    if index_path_in(root).exists() or reader_builds(root):
        _ = update_in(root, build=reader_builds(root))
    return index_path_in(root).exists()


def refresh() -> bool:
    """Bring the current index up to date for a typed reader. Return False when an older index must serve it."""
    root = store.root()
    if reader_update(root):
        return True
    if not read_path_in(root).exists():
        raise IndexNotReady
    with closing(read_only()) as connection:
        completed = cast(tuple[str], connection.execute("SELECT value FROM meta WHERE key = 'updated_at'").fetchone())
    print(f"The new index is not ready. These rows are from {datetime.fromtimestamp(float(completed[0])):%Y-%m-%d %H:%M}.",
          file=sys.stderr)
    return False


@contextmanager
def report_reader() -> Generator[sqlite3.Connection]:
    """Open an updated index for a typed report. An older index can lack a table or a column of the report."""
    updated = refresh()
    with closing(read_only()) as connection:
        try:
            yield connection
        except sqlite3.OperationalError as error:
            if updated:
                raise
            raise IndexNotReady from error


def has_numeric_update_time(connection: sqlite3.Connection) -> bool:
    """Return whether the index has a numeric completion time."""
    completed = cast(tuple[str | None] | None, connection.execute(
        "SELECT value FROM meta WHERE key = 'updated_at'"
    ).fetchone())
    if completed is None:
        return False
    try:
        _ = float(str(completed[0]))
    except ValueError:
        return False
    return True


def read_started_path_in(root: Path) -> Path:
    """Return the file that counts the updates that started their reads and the updates that completed."""
    return root / READ_STARTED_NAME


@dataclass(frozen=True)
class ReadCounts:
    """The index that the last update named, the count of updates that started reads and the count that completed."""

    name: str
    started: int
    done: int


NO_READ_COUNTS = ReadCounts("", 0, 0)


def read_counts_in(root: Path) -> ReadCounts:
    """Read the update counts. A missing or unreadable file counts no update."""
    try:
        name, started, done = read_started_path_in(root).read_text(encoding="utf-8").split()
        return ReadCounts(name, int(started), int(done))
    except (OSError, ValueError):
        return NO_READ_COUNTS


def record_read_counts(root: Path, counts: ReadCounts) -> None:
    """Replace the update counts in one step, under the update lock."""
    stamp = read_started_path_in(root)
    pending = stamp.with_name(f"{stamp.name}.{os.getpid()}.tmp")
    _ = pending.write_text(f"{counts.name} {counts.started} {counts.done}\n", encoding="utf-8")
    os.replace(pending, stamp)


LOADED_FILE = os.stat(__file__)


def may_write(root: Path) -> bool:
    """Only the installed code that this process loaded writes the live record's index.

    A checkout copy, or an installed process that started before a new install, writes nothing there.
    """
    if isinstance(shared_state_access(Path(__file__), "buildlog/index.py", (root,)), SharedStateRefused):
        return False
    try:
        now = os.stat(__file__)
    except OSError:
        return False
    return (now.st_ino, now.st_mtime_ns) == (LOADED_FILE.st_ino, LOADED_FILE.st_mtime_ns)


@contextmanager
def gate_history_reader() -> Generator[sqlite3.Connection]:
    """Read the gate history: this code's index, else the newest complete one with these gate tables.

    With no such index, the reader sees an empty schema, as on a new machine.
    """
    root = store.root()
    current = index_path_in(root)

    def newest() -> Path:
        path = current if current.exists() else complete_gate_index_in(root)
        return current if isinstance(path, NoCompleteGateIndex) else path

    if current.exists() or any(root.glob("*/*.jsonl")):
        _ = reader_update(root)
    if any(root.glob(f"{INDEX_PREFIX}-*{INDEX_SUFFIX}")) and newest().exists():
        connection = open_selected(newest)
    else:
        connection = sqlite3.connect(":memory:")
        create_schema(connection)
    with closing(connection):
        yield connection


def update_in(root: Path, *, build: bool = True) -> int:
    """Update the index in the selected build log root. Build a missing one, unless the caller only reads.

    A caller that waited for the lock while another update started its reads after the caller's request
    and completed reads nothing: that update already holds each line written before the request.
    The counts use no clock, so a clock change or a mocked time cannot skip a needed read.
    """
    if not may_write(root):
        return 0
    root.mkdir(parents=True, exist_ok=True)
    requested = read_counts_in(root).started
    lines = 0
    while True:
        if build:
            lines += build_missing_in(root, index_path_in(root))
        with update_lock_in(root):
            # A person or a cleanup can remove the index before this caller gets the lock.
            if index_path_in(root).exists():
                return lines + _update_present_in(root, requested)
        if not build:
            return 0


def _update_present_in(root: Path, requested: int) -> int:
    """Read the new lines into the current index, under the update lock."""
    current = index_path_in(root)
    counts = read_counts_in(root)
    if counts.name == current.name and counts.done > requested:
        # An older updater can complete the refresh without installing these indexes.
        with closing(sqlite3.connect(current, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)) as connection:
            _restore_indexes(connection, UNHASHED_INDEXES)
        return 0
    started = counts.started + 1
    # This count is written before the first file read. A request that read a lower count can skip after it completes.
    record_read_counts(root, ReadCounts(current.name, started, counts.done))
    connection = open_for_update(current)
    try:
        _ = connection.execute("BEGIN IMMEDIATE")
        known = {
            path: (offset, stored)
            for path, offset, stored in cast(
                list[tuple[str, int, str]], connection.execute("SELECT path, offset, marks FROM files").fetchall()
            )
        }
        stored_root = cast(tuple[str] | None, connection.execute("SELECT value FROM meta WHERE key = 'root'").fetchone())
        if stored_root != (str(root),):
            _ = connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('root', ?)", (str(root),))
        lines = 0
        touched_calls: set[str] = set()
        verified_read_sets: VerifiedReadSets = {}
        present: set[str] = set()
        for path in sorted(root.glob("*/*.jsonl")):
            src = path.relative_to(root).as_posix()
            present.add(src)
            lines += read_file(connection, path, src, known.get(src), touched_calls, verified_read_sets)
        for gone in set(known) - present:
            forget(connection, gone)
        if touched_calls:
            resolve_mac_repositories(connection, touched_calls)
        if connection.total_changes or not has_numeric_update_time(connection):
            _ = connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('updated_at', ?)",
                                   (str(time.time()),))
        _ = connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            _ = connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    record_read_counts(root, ReadCounts(current.name, started, started))
    cleanup_unused_indexes(root, current)
    return lines


def reindex() -> int:
    """Build a new index from the first line, then replace the current one; returns the lines read.

    Readers and updates use the current index until the new one is complete.
    """
    root = store.root()
    if not may_write(root):
        return 0
    root.mkdir(parents=True, exist_ok=True)
    current = index_path_in(root)
    # The lock file stays: a second `reindex` can wait for it.
    with _build_lock(current), _staged_index(root, current) as (staging, lines), update_lock_in(root):
        _finish_log(current)
        # No completed read counts for the new file until the update below ends, so a waiting update reads its lines.
        counts = read_counts_in(root)
        record_read_counts(root, ReadCounts(staging.name, counts.started, 0))
        _remove_sidecars(current)
        os.replace(staging, current)
        _sync_folder(root)
        # The lines that arrived during the build are only in the old index.
        return lines + _update_present_in(root, counts.done)


def _finish_log(current: Path) -> None:
    """Move the write-ahead log into the index file, so a reader needs no log when the replacement removes it."""
    if not current.exists():
        return
    with suppress(sqlite3.DatabaseError), closing(sqlite3.connect(current, timeout=BUSY_TIMEOUT_MS / 1000)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").close()


def read_only() -> sqlite3.Connection:
    """Open the current index, or the newest older complete one while the current index is missing."""
    connection = open_selected(lambda: read_path_in(store.root()))
    _ = connection.execute("PRAGMA query_only = ON")
    return connection
