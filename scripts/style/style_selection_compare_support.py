"""Compare the effects of Python and Rust selection."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

from scripts.lib.atomic_file import write_text_atomic
from scripts.style.style_config import ReaderSource
from scripts.style.style_ledger import LEDGER_REVISION_EXEMPT_PREFIX
from scripts.style.style_stage_times import StageReport

LedgerRows = dict[str, list[tuple[object, ...]]]

# Python stores refill memos in these tables. Rust stores its facts separately.
PYTHON_REFILL_MEMO = frozenset({"refill_cells", "refill_finding_results", "refill_findings", "refill_inputs",
                               "refill_objects", "refill_results", "refill_tables"})
LEDGER_TIMESTAMPS = frozenset({"built_at", "corrected_at", "created_at", "processed_at", "recorded_at",
                               "since", "synced_at", "unfolded_at", "updated_at", "widened_at"})


def ledger_rows(database: Path) -> LedgerRows:
    """Read selection effects without write timestamps or Python refill memos."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        tables = cast(list[tuple[str]], connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall())
        rows: LedgerRows = {}
        for (table,) in tables:
            # Each ledger write assigns a random revision.
            if table in PYTHON_REFILL_MEMO or table == "ledger_revision":
                continue
            quoted_table = quote_identifier(table)
            columns = [quote_identifier(name) for _, name, *_ in cast(list[tuple[object, str]], connection.execute(
                f"PRAGMA table_info({quoted_table})").fetchall()) if name not in LEDGER_TIMESTAMPS]
            query = f"SELECT {','.join(columns)} FROM {quoted_table}"
            parameters: tuple[str, ...] = ()
            if table == "refill_dependencies":
                parameters = tuple(sorted(PYTHON_REFILL_MEMO))
                placeholders = ",".join("?" for _ in parameters)
                query += f" WHERE consumer_table NOT IN ({placeholders})"
            rows[table] = sorted(cast(list[tuple[object, ...]], connection.execute(query, parameters).fetchall()),
                                 key=repr)
    return rows


def python_memo_tables(connection: sqlite3.Connection, schema: Literal["main", "memo"]) -> tuple[str, ...]:
    rows = cast(list[tuple[str]], connection.execute(
        f"SELECT name FROM {schema}.sqlite_schema WHERE type='table' AND substr(name, 1, ?) = ? ORDER BY name",
        (len(LEDGER_REVISION_EXEMPT_PREFIX), LEDGER_REVISION_EXEMPT_PREFIX),
    ).fetchall())
    return tuple(quote_identifier(name) for (name,) in rows)


def save_python_memo(database: Path, memo: Path) -> None:
    """Save only the refill cache from the trial ledger."""
    memo.unlink(missing_ok=True)
    with closing(sqlite3.connect(memo, uri=True)) as connection, connection:
        _ = connection.execute("ATTACH DATABASE ? AS memo", (database.as_uri() + "?mode=ro",))
        for table in python_memo_tables(connection, "memo"):
            _ = connection.execute(f"CREATE TABLE main.{table} AS SELECT * FROM memo.{table}")


def restore_python_memo(database: Path, memo: Path) -> None:
    """Clear the captured refill cache and restore a warm cache if one exists."""
    with closing(sqlite3.connect(database, uri=True)) as connection, connection:
        tables = python_memo_tables(connection, "main")
        for table in tables:
            _ = connection.execute(f"DELETE FROM main.{table}")
        if memo.is_file():
            _ = connection.execute("ATTACH DATABASE ? AS memo", (memo.as_uri() + "?mode=ro",))
            for table in python_memo_tables(connection, "memo"):
                _ = connection.execute(f"INSERT INTO main.{table} SELECT * FROM memo.{table}")


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class SelectionEffects:
    status: int
    output: str
    plan: str
    tables: LedgerRows
    files: dict[Path, bytes | str]


def normalize_reply(output: str) -> str:
    return "".join(line for line in output.splitlines(keepends=True) if not line.startswith("no available work: "))


def effect_files(paths: Iterable[tuple[Path, Path]]) -> dict[Path, bytes | str]:
    """Read the effect files under their original paths."""
    files: dict[Path, bytes | str] = {}
    for original, copy in paths:
        entries = copy.rglob("*") if copy.is_dir() and not copy.is_symlink() else (copy,)
        for entry in entries:
            name = original / entry.relative_to(copy) if entry != copy else original
            if entry.is_symlink():
                files[name] = str(entry.readlink())
            elif entry.is_file():
                files[name] = entry.read_bytes()
    return files


def differences(python: SelectionEffects, rust: SelectionEffects) -> Iterator[str]:
    if (python.status, python.output) != (rust.status, rust.output):
        yield f"reply output\n  python exit {python.status}: {python.output!r}\n  rust exit {rust.status}: {rust.output!r}\n"
    if python.plan != rust.plan:
        yield f"plan text\n  python: {python.plan!r}\n  rust: {rust.plan!r}\n"
    for table in sorted(python.tables.keys() | rust.tables.keys()):
        left, right = python.tables.get(table), rust.tables.get(table)
        if left != right:
            yield f"table {table}\n  python: {left!r}\n  rust: {right!r}\n"
    for path in sorted(python.files.keys() | rust.files.keys()):
        left, right = python.files.get(path), rust.files.get(path)
        if left != right:
            yield f"file {path}\n  python: {left!r}\n  rust: {right!r}\n"


class ScopeReadings(TypedDict):
    seconds: float
    memory_peak: str
    pids_peak: str


class SelectionMeasurement(TypedDict):
    seconds: float
    memory_peak_bytes: int
    peak_tasks: int


type BlockedReply = Literal["repair_first", "unavailable"]
type TrialReply = BlockedReply | Literal["assigned", "resume", "merge_wait", "sync_wait", "structure_wait",
                                        "style_branch_wait", "failed", "unknown"]
type Scenario = Literal["cold", "no_change", "one_commit", "assign"]
type ComparisonPath = Literal["new-work", "resume"]
type ComparisonStatus = Literal["same", "differ", "staff changed", "reader failed"]


class ReaderFailure(TypedDict):
    exit_code: int
    diagnostic: str


class ComparisonTrial(TypedDict):
    seconds: float
    memory_peak_bytes: int | None
    reply_kind: TrialReply
    refill_paths: list[ComparisonPath]
    failure: NotRequired[ReaderFailure]


class ComparisonResult(TypedDict):
    stamp: str
    tip: str
    status: ComparisonStatus
    python: ComparisonTrial
    rust: ComparisonTrial


class ComparisonAttempt(ComparisonResult):
    path: ComparisonPath
    number: int


class ComparisonTotals(TypedDict):
    same: int
    differ: int
    unresolved: int


class UnresolvedComparison(TypedDict):
    path: ComparisonPath
    number: int
    reason: Literal["path not reached", "staff retry limit", "reader failed"]


class ComparisonReport(TypedDict):
    schema: Literal[1]
    unit: str
    requested_per_path: int
    staff_retry_limit: int
    status: Literal["same", "differ", "unresolved", "incomplete"]
    runs: list[ComparisonAttempt]
    totals: dict[ComparisonPath, ComparisonTotals]
    staff_changed: int
    unresolved: list[UnresolvedComparison]


class Trial(SelectionMeasurement):
    load_average_1m: float
    exit_code: int
    reply_kind: TrialReply
    adapter_stages: list[StageReport] | Literal["not measured"]
    rust_stages: list[StageReport] | Literal["not measured"]
    diagnostic: str


class MeasuredScenario(TypedDict):
    trials: int
    median_seconds: float
    p95_seconds: float
    max_seconds: float
    target_seconds: float
    status: Literal["met", "missed"]


class ScenarioNotReached(TypedDict):
    trials: Literal[0]
    target_seconds: float
    status: Literal["not reached"]


class InsufficientSamples(TypedDict):
    trials: int
    requested_trials: int
    target_seconds: float
    status: Literal["insufficient samples"]


type ScenarioSummary = MeasuredScenario | ScenarioNotReached | InsufficientSamples
type WarmupStatus = Literal["ready", "blocked", "store unusable", "failed"]


class WarmupReport(TypedDict):
    trial: Trial
    status: WarmupStatus


class ScenarioReport(TypedDict):
    summary: ScenarioSummary
    trials: list[Trial]
    blocked: dict[BlockedReply, int]
    warmup: NotRequired[WarmupReport]


class MeasurementReport(TypedDict):
    schema: Literal[1]
    tip: str
    unit: str
    source: NotRequired[ReaderSource]
    scenarios: dict[Scenario, ScenarioReport]


def run_in_scope(report: Path, command: list[str], *, memory_limit: int = 2**31) -> int:
    """Read cgroup peaks before the scope exits."""
    membership = Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
    control_group = next((line[3:] for line in membership if line.startswith("0::")), "")
    if not control_group.endswith(".scope"):
        raise ValueError("cannot identify the trial's cgroup v2 scope")
    cgroup = Path("/sys/fs/cgroup") / control_group.lstrip("/")
    if ((cgroup / "memory.max").read_text().strip() != str(memory_limit)
            or (cgroup / "memory.swap.max").read_text().strip() != "0"):
        raise ValueError(f"the trial scope does not enforce a {memory_limit}-byte memory limit and no swap")
    started = time.monotonic()
    result = subprocess.run(command, check=False)
    readings: ScopeReadings = {
        "seconds": time.monotonic() - started,
        "memory_peak": (cgroup / "memory.peak").read_text(),
        "pids_peak": (cgroup / "pids.peak").read_text(),
    }
    write_text_atomic(report, json.dumps(readings))
    events = dict(line.split(maxsplit=1) for line in (cgroup / "memory.events").read_text().splitlines())
    if int(events["oom_kill"]):
        print(f"trial scope: the {memory_limit}-byte memory limit killed a process", file=sys.stderr)
        return 137
    return result.returncode


def read_scope_measurement(report: Path) -> SelectionMeasurement:
    payload = cast(object, json.loads(report.read_text(encoding="utf-8")))
    if not isinstance(payload, dict):
        raise ValueError("scope measurements must be a JSON object")
    readings = cast(dict[str, object], payload)
    seconds = readings.get("seconds")
    memory = readings.get("memory_peak")
    tasks = readings.get("pids_peak")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds < math.inf:
        raise ValueError("scope measurements need a finite nonnegative duration")
    if not isinstance(memory, str) or not isinstance(tasks, str):
        raise ValueError("scope measurements need memory and task peaks")
    memory_peak, peak_tasks = int(memory), int(tasks)
    if memory_peak < 0 or peak_tasks < 0:
        raise ValueError("scope measurements need nonnegative peaks")
    return {"seconds": seconds, "memory_peak_bytes": memory_peak, "peak_tasks": peak_tasks}


def reply_kind(output: str, exit_code: int) -> TrialReply:
    if exit_code == 0 and any(re.fullmatch(r"phase written: \d+", line) for line in output.splitlines()):
        return "assigned"
    last_line = output.rstrip().rsplit("\n", maxsplit=1)[-1]
    prefixes: tuple[tuple[str, TrialReply], ...] = (
        ("resume ", "resume"), ("repair first", "repair_first"), ("waiting for merge:", "merge_wait"),
        ("board unavailable:", "unavailable"), ("waiting for sync", "sync_wait"),
        ("waiting for structure:", "structure_wait"), ("merge the style branch first:", "style_branch_wait"),
    )
    for prefix, kind in prefixes:
        if last_line.startswith(prefix):
            return kind
    return "failed" if exit_code else "unknown"


def summarize_trials(trials: list[Trial], target: float, scenario: Scenario,
                     requested_trials: int) -> MeasuredScenario | InsufficientSamples:
    counted = [trial for trial in trials if trial["reply_kind"] not in ("repair_first", "unavailable")
               and (scenario != "assign" or trial["reply_kind"] == "assigned")]
    seconds = sorted(trial["seconds"] for trial in counted)
    if len(seconds) < requested_trials:
        return {"trials": len(seconds), "requested_trials": requested_trials, "target_seconds": target,
                "status": "insufficient samples"}
    maximum = seconds[-1]
    p95 = seconds[math.ceil(0.95 * len(seconds)) - 1]
    met = (maximum if scenario == "cold" else p95) < target and all(trial["reply_kind"] != "failed" for trial in counted)
    return {"trials": len(seconds), "median_seconds": statistics.median(seconds),
            "p95_seconds": p95, "max_seconds": maximum,
            "target_seconds": target, "status": "met" if met else "missed"}
