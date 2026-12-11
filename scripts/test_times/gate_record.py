"""Read module times and append gate runs to the build log."""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import stat
import statistics
from pathlib import Path
import sys
import time
from typing import Final, Literal, NotRequired, TypedDict, cast, get_args

from scripts.buildlog.store import CLOUD_GATE_SOURCE
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.boot_identity import boot_identity
from scripts.lib.process_start import Started, process_start


TestStatus = Literal["pass", "fail", "error", "skip", "expected_failure", "unexpected_success"]
_TEST_STATUSES = frozenset(cast(tuple[str, ...], get_args(TestStatus)))
# A test with one of these statuses fails its module.
FAILED_STATUSES: Final[frozenset[TestStatus]] = frozenset(("fail", "error", "unexpected_success"))


class TestTime(TypedDict):
    test: str
    s: float
    status: TestStatus


class ModuleReadAudit(TypedDict):
    config_reads: list[str]
    used_reads: list[str]


class ModuleTimes(TypedDict):
    config_reads: NotRequired[list[str]]
    folder_scans: NotRequired[list[str]]
    content_reads: NotRequired[list[str]]
    # The files and folders (a folder ends with "/") that the module and its children used; List 780 measures it.
    used_reads: NotRequired[list[str]]
    input_key: NotRequired[str]
    read_audit: NotRequired[ModuleReadAudit]
    read_audit_incomplete: NotRequired[bool]
    wall_s: float
    cpu_s: float
    tests_s: float
    tests_run: int
    failures: int
    errors: int
    skipped: int
    tests: list[TestTime]


# The (suite, module) of the gate job that only checks types.
TYPE_CHECK_JOB: Final = ("types", "basedpyright")


class ModuleRun(TypedDict):
    # Older records can omit the module times.
    started_at: NotRequired[str]
    ended_at: NotRequired[str]
    config_reads: NotRequired[list[str]]
    folder_scans: NotRequired[list[str]]
    content_reads: NotRequired[list[str]]
    used_reads: NotRequired[list[str]]
    input_key: NotRequired[str]
    reuse_evidence: NotRequired[Literal["clean", "unstable"]]
    stop_reason: NotRequired[str]
    suite: str
    module: str
    attempt: int
    wall_s: float
    cpu_s: float
    peak_mib: float
    status: int
    tests_run: int
    failures: int
    errors: int
    skipped: int
    tests_s: float
    tests: list[TestTime]
    restart: str
    times_missing: str
    log: str


class ReusedModuleRow(TypedDict):
    suite: str
    module: str
    source_run: str
    input_key: str


@dataclass(frozen=True)
class ReusedModule:
    suite: str
    module: str
    source_run: str
    input_key: str

    @property
    def name(self) -> str:
        return f"{self.suite}/{self.module}"

    @property
    def path(self) -> str:
        return f"scripts/{self.name}"

    def row(self) -> ReusedModuleRow:
        return {"suite": self.suite, "module": self.module, "source_run": self.source_run,
                "input_key": self.input_key}


@dataclass(frozen=True)
class ModulePass:
    """The input key and recorded reads from one clean first attempt."""

    module: ReusedModule
    reads: ModuleReadAudit

    def row(self) -> dict[str, object]:
        return {**self.module.row(), **self.reads}


def reused_module(row: Mapping[str, object]) -> ReusedModule:
    suite, module, source_run, key = (row.get(field) for field in ("suite", "module", "source_run", "input_key"))
    if (not isinstance(suite, str) or not isinstance(module, str) or not isinstance(source_run, str)
            or not isinstance(key, str) or not valid_module_key(key)
            or not source_run or any(char.isspace() for char in source_run)
            or "/" in suite or not module.rsplit("/", 1)[-1].startswith("test_") or not module.endswith(".py")
            or any(part in {"", ".", ".."} or "\x00" in part or "\r" in part or "\n" in part
                   for part in (suite, *module.split("/")))):
        raise ValueError("Invalid reused module")
    return ReusedModule(suite, module, source_run, key)


def read_strings(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in cast(list[object], value)):
        raise ValueError("Expected a recorded read list")
    return cast(list[str], value)


def module_pass(row: Mapping[str, object]) -> ModulePass:
    return ModulePass(reused_module(row), {"config_reads": read_strings(row.get("config_reads")),
                                          "used_reads": read_strings(row.get("used_reads"))})


class SuiteRun(TypedDict):
    suite: str
    wall_s: float
    status: int


GateEnd = Literal["normal", "red", "sigterm"]


class GateFolderOwner(TypedDict):
    pid: int
    process_start: NotRequired[str]
    boot_id: NotRequired[str]


class GateFolderStart(GateFolderOwner):
    folder: str
    sha: str
    branch: str
    step: str


class GateFolderEnd(GateFolderOwner):
    suite_folders: list[str]
    end: GateEnd


STOPPED_ON_RED_REASON = "stopped at a red module"


class StoppedOnRedRecord(TypedDict):
    red: list[str]
    did_not_run: list[str]
    exceeded_rerun_limit: NotRequired[int]


class GateRun(TypedDict):
    vcpus: NotRequired[int]
    pid: NotRequired[int]
    process_start: NotRequired[str]
    boot_id: NotRequired[str]
    suite_folders: NotRequired[list[str]]
    end: NotRequired[GateEnd]
    stopped_on_red: NotRequired[StoppedOnRedRecord]
    reused_modules: NotRequired[list[ReusedModuleRow]]
    step: str
    dirty_paths: list[str]
    dirty_path_count: int
    started_at: str
    ended_at: str
    wall_s: float
    hold_wait_s: float
    selection: str
    reason: str
    status: int
    max_jobs: int
    peak_mib: float
    cap_mib: float
    checkout: str
    branch: str
    sha: str
    tree: str
    source: str
    aborted: bool
    dirty: bool
    suites: list[SuiteRun]
    modules: list[ModuleRun]
    slow_test_s: float


class GateRunRecord(GateRun):
    kind: str
    v: int
    id: str
    host: str
    tests_run: int


@dataclass(frozen=True)
class NoModuleTimes:
    reason: str


@dataclass(frozen=True)
class WallClockSpan:
    """The wall-clock epoch seconds for one module attempt."""
    started_at: float
    ended_at: float


@dataclass(frozen=True)
class WallClockNotRecorded:
    """The attempt has no recorded wall-clock span."""
    reason: str


@dataclass(frozen=True)
class RecordedConfigReads:
    """The module recorded its reads, including a known empty set."""

    stems: frozenset[str]


@dataclass(frozen=True)
class NoConfigReadRecord:
    """The module has no usable record of its config reads."""


def config_read_record(value: object) -> RecordedConfigReads | NoConfigReadRecord:
    if value is None:
        return NoConfigReadRecord()
    if not isinstance(value, list) or not all(isinstance(stem, str) for stem in cast(list[object], value)):
        raise ValueError("expected a list of config stems")
    return RecordedConfigReads(frozenset(cast(list[str], value)))


@dataclass(frozen=True)
class ListedDirectory:
    """The module listed the direct entries of one repository folder."""

    path: str


@dataclass(frozen=True)
class RecursiveDirectory:
    """The module walked every path under one repository folder."""

    prefix: str


@dataclass(frozen=True)
class WholeRepository:
    """Every repository path is within this scan."""


@dataclass(frozen=True)
class RecordedFolderScans:
    """The module recorded its repository listings, including an empty set."""

    folders: frozenset[ListedDirectory | RecursiveDirectory | WholeRepository]


@dataclass(frozen=True)
class NoFolderScanRecord:
    """The module has no usable record of its repository listings."""


@dataclass(frozen=True)
class RecordedContentReads:
    """The module recorded repository file reads, including an empty set."""

    paths: frozenset[str]


@dataclass(frozen=True)
class NoContentReadRecord:
    """The module has no usable record of repository file reads."""


@dataclass(frozen=True)
class ModuleReadRecord:
    config_reads: RecordedConfigReads | NoConfigReadRecord
    folder_scans: RecordedFolderScans | NoFolderScanRecord
    content_reads: RecordedContentReads | NoContentReadRecord


def module_read_record(configs: object, folders: object, contents: object) -> ModuleReadRecord:
    """Keep absent fields separate from recorded empty fields."""
    config_record = config_read_record(configs)
    folder_record: RecordedFolderScans | NoFolderScanRecord = NoFolderScanRecord()
    if folders is not None:
        if not isinstance(folders, list) or not all(isinstance(path, str) for path in cast(list[object], folders)):
            raise ValueError("expected a list of scanned folders")
        decoded: set[ListedDirectory | RecursiveDirectory | WholeRepository] = set()
        for path in cast(list[str], folders):
            decoded.add(WholeRepository() if path == "/" else RecursiveDirectory(path[:-1])
                        if path.endswith("/") else ListedDirectory(path))
        folder_record = RecordedFolderScans(frozenset(decoded))
    content_record: RecordedContentReads | NoContentReadRecord = NoContentReadRecord()
    if contents is not None:
        if not isinstance(contents, list) or not all(isinstance(path, str) for path in cast(list[object], contents)):
            raise ValueError("expected a list of repository file reads")
        content_record = RecordedContentReads(frozenset(cast(list[str], contents)))
    return ModuleReadRecord(config_record, folder_record, content_record)


def used_read_record(configs: object, paths: list[str]) -> ModuleReadRecord:
    """Convert a used-read list to the records the folder matcher reads."""
    folders: list[str] = []
    files: list[str] = []
    for path in paths:
        if path.endswith("/**"):
            folders.append(path[:-2])
        elif path.endswith("/"):
            folders.append(path[:-1] or ".")
        else:
            files.append(path)
    return module_read_record(configs, folders, files)


def folder_scan_strings(scans: RecordedFolderScans) -> list[str]:
    """Encode the named folder states in the existing JSON format."""
    return sorted(folder.path if isinstance(folder, ListedDirectory)
                  else folder.prefix + "/" if isinstance(folder, RecursiveDirectory) else "/"
                  for folder in scans.folders)


# A gate run row repeated the folder scans and content reads of each module, so a row grew to about
# 10.8 MB and the AWS month file to 16 GB. A row now names each set by the sha256 of its JSON text.
# The set file holds that text in the read-sets folder of the host folder. An older row keeps its
# lists, and the index reads both forms the same way.
READ_SETS_FOLDER: Final = "read-sets"
type ReadSetField = Literal["folder_scans", "content_reads", "used_reads"]
# Each list field and the field that names its kept set.
READ_SET_FIELDS: Final[tuple[tuple[ReadSetField, str], ...]] = (("folder_scans", "folder_scans_set"),
                                                                ("content_reads", "content_reads_set"),
                                                                ("used_reads", "used_reads_set"))
READ_SET_DIGEST: Final = re.compile(r"[0-9a-f]{64}")


def read_set_text(field: ReadSetField, value: object) -> str | None:
    """Return the canonical JSON text of a read list, or None when the module has no record.

    A value that is not a list of paths raises ValueError.
    """
    if field == "used_reads":
        if value is None:
            return None
        if not isinstance(value, list) or not all(isinstance(entry, str) for entry in cast(list[object], value)):
            raise ValueError(f"expected a list of {field} entries")
        return json.dumps(sorted(set(cast(list[str], value))))
    if field == "folder_scans":
        folders = module_read_record(None, value, None).folder_scans
        return json.dumps(folder_scan_strings(folders)) if isinstance(folders, RecordedFolderScans) else None
    contents = module_read_record(None, None, value).content_reads
    return json.dumps(sorted(contents.paths)) if isinstance(contents, RecordedContentReads) else None


def read_set_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_set_path(host_folder: Path, digest: str) -> Path:
    return host_folder / READ_SETS_FOLDER / digest[:2] / f"{digest}.json"


def kept_read_sets(module: Mapping[str, object], host_folder: Path) -> dict[str, object]:
    """Move each read list of one module to its set file; a list that cannot be kept stays in the row."""
    kept = dict(module)
    for field, set_field in READ_SET_FIELDS:
        try:
            text = read_set_text(field, module.get(field))
        except ValueError:
            continue
        if text is None:
            continue
        digest = read_set_digest(text)
        path = read_set_path(host_folder, digest)
        try:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                write_text_atomic(path, text)
        except OSError:
            continue
        del kept[field]
        kept[set_field] = digest
    return kept


def row_with_kept_read_sets(row: Mapping[str, object], host_folder: Path) -> dict[str, object]:
    """Return a gate run row whose module read lists name their set files."""
    modules = row.get("modules")
    if not isinstance(modules, list):
        return dict(row)
    return {**row, "modules": [kept_read_sets(cast(Mapping[str, object], module), host_folder)
                               if isinstance(module, dict) else module
                               for module in cast(list[object], modules)]}


def kept_read_set_text(host_folder: Path, field: ReadSetField, digest: object) -> str | None:
    """Read the canonical text of a kept set; None when the name, the file or its text is not valid."""
    if not isinstance(digest, str) or not READ_SET_DIGEST.fullmatch(digest):
        return None
    try:
        data = read_set_path(host_folder, digest).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            return None
        text = data.decode("utf-8")
        canonical = read_set_text(field, cast(object, json.loads(text)))
    except (OSError, ValueError, RecursionError):
        return None
    return text if canonical == text else None


@dataclass(frozen=True)
class TimingNotApplicable:
    """The type-check job runs no tests and writes no timing file."""


@dataclass(frozen=True)
class Execution:
    """One finished gate job, including each hold restart and retry."""
    suite: str
    module: str
    wall_s: float
    cpu_s: float
    peak_mib: float
    status: int
    restart: Literal["", "hold"]
    times: ModuleTimes | NoModuleTimes | TimingNotApplicable
    output: str
    wall_clock: WallClockSpan | WallClockNotRecorded = field(default=WallClockNotRecorded("not recorded"), kw_only=True)
    stop_reason: str = field(default="", kw_only=True)


def _fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return cast(dict[str, object], value)


def _seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("expected seconds as a number")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("expected finite, nonnegative seconds")
    return seconds


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("expected a nonnegative integer")
    return value


def _test_time(value: object) -> TestTime:
    fields = _fields(value)
    test = fields["test"]
    status = fields["status"]
    if not isinstance(test, str):
        raise ValueError("expected a test name")
    if not isinstance(status, str) or status not in _TEST_STATUSES:
        raise ValueError("invalid test status")
    return {"test": test, "s": _seconds(fields["s"]), "status": cast(TestStatus, status)}


def read_module_times(path: Path) -> ModuleTimes | NoModuleTimes:
    """Validate the complete file before returning module times."""
    try:
        decoded = cast(object, json.loads(path.read_text(encoding="utf-8")))
        fields = _fields(decoded)
        tests = fields["tests"]
        if not isinstance(tests, list):
            raise ValueError("expected a list of test times")
        times: ModuleTimes = {
            "wall_s": _seconds(fields["wall_s"]),
            "cpu_s": _seconds(fields["cpu_s"]),
            "tests_s": _seconds(fields["tests_s"]),
            "tests_run": _count(fields["tests_run"]),
            "failures": _count(fields["failures"]),
            "errors": _count(fields["errors"]),
            "skipped": _count(fields["skipped"]),
            "tests": [_test_time(test) for test in cast(list[object], tests)],
        }
        reads = module_read_record(fields.get("config_reads"), fields.get("folder_scans"), fields.get("content_reads"))
        if isinstance(reads.config_reads, RecordedConfigReads):
            times["config_reads"] = sorted(reads.config_reads.stems)
        if isinstance(reads.folder_scans, RecordedFolderScans):
            times["folder_scans"] = folder_scan_strings(reads.folder_scans)
        if isinstance(reads.content_reads, RecordedContentReads):
            times["content_reads"] = sorted(reads.content_reads.paths)
        used = fields.get("used_reads")
        if isinstance(used, list) and all(isinstance(path, str) for path in cast(list[object], used)):
            times["used_reads"] = sorted(cast(list[str], used))
        return times
    except (OSError, UnicodeError, ValueError, KeyError, OverflowError, RecursionError) as error:
        return NoModuleTimes(f"{path}: {str(error).replace(chr(10), ' ')}")


def kept_tests(times: ModuleTimes, slow_test_s: float) -> list[TestTime]:
    """Keep failures and tests that meet the time threshold."""
    return sorted(
        (test for test in times["tests"]
         if test["status"] in FAILED_STATUSES or test["s"] >= slow_test_s),
        key=lambda test: test["s"], reverse=True,
    )


def slow_test_s() -> float:
    return conf.read("test_times").number("slow_test_s")


def valid_module_key(key: object) -> bool:
    return isinstance(key, str) and re.fullmatch(r"[1-9][0-9]*:[0-9a-f]{64}", key) is not None


def keep_module_read_audit(times: ModuleTimes, *, transport: bool) -> None:
    if ("used_reads" not in times or "config_reads" not in times or len(times["tests"]) < times["tests_run"]
            or any(test["status"] in FAILED_STATUSES for test in times["tests"])):
        times["read_audit_incomplete"] = True
    if transport and "used_reads" in times and "config_reads" in times:
        # The Mac guest sends its audit before the controller builds the record.
        times["read_audit"] = {"used_reads": times["used_reads"], "config_reads": times["config_reads"]}


def stop_counts(stop_reason: str) -> bool:
    """Count a kill by the module time limit, a memory stop and a tripwire as a module result."""
    return stop_reason in ("", "tripwire", "memory limit") or stop_reason.startswith("killed:")


def module_reuse_evidence(job: Execution, *, failed_before: bool) -> Literal["clean", "unstable"] | None:
    """Name a module result as reuse proof: unstable for a real failure, None when the attempt proves nothing."""
    if (job.suite, job.module) == TYPE_CHECK_JOB or isinstance(job.times, TimingNotApplicable):
        return None
    if job.restart or not stop_counts(job.stop_reason):
        return None
    times = job.times
    if job.status or failed_before or (isinstance(times, dict) and (
            times["failures"] or times["errors"] or any(test["status"] in FAILED_STATUSES for test in times["tests"]))):
        return "unstable"
    if (not isinstance(job.wall_clock, WallClockSpan) or job.wall_clock.ended_at < job.wall_clock.started_at
            or isinstance(times, NoModuleTimes) or times.get("read_audit_incomplete")
            or ("used_reads" in times and len(times["tests"]) < times["tests_run"])):
        return None
    if valid_module_key(times.get("input_key")) and (
            "read_audit" in times or ("used_reads" in times and "config_reads" in times)):
        return "clean"
    return None


def module_runs(executions: Sequence[Execution], slow_test_s: float) -> list[ModuleRun]:
    """Keep each attempt and select its test times with one threshold."""
    from scripts.buildlog import store

    failed: set[tuple[str, str]] = set()
    attempts: dict[tuple[str, str], int] = {}
    modules: list[ModuleRun] = []
    for job in executions:
        key = (job.suite, job.module)
        attempts[key] = attempts.get(key, 0) + 1
        module: ModuleRun = {
            "suite": job.suite, "module": job.module, "attempt": attempts[key],
            "wall_s": job.wall_s, "cpu_s": job.cpu_s, "peak_mib": job.peak_mib,
            "status": job.status, "tests_run": 0, "failures": 0, "errors": 0,
            "skipped": 0, "tests_s": 0.0, "tests": [], "restart": job.restart,
            "times_missing": job.times.reason if isinstance(job.times, NoModuleTimes) else "",
            "log": "",
        }
        if isinstance(job.wall_clock, WallClockSpan):
            module["started_at"] = store.utc_iso(job.wall_clock.started_at)
            module["ended_at"] = store.utc_iso(job.wall_clock.ended_at)
        if job.stop_reason:
            module["stop_reason"] = job.stop_reason
        if evidence := module_reuse_evidence(job, failed_before=key in failed):
            module["reuse_evidence"] = evidence
        if job.status and not job.restart and stop_counts(job.stop_reason):
            failed.add(key)
        if not isinstance(job.times, (NoModuleTimes, TimingNotApplicable)):
            times = job.times
            audit = times.get("read_audit")
            configs = audit["config_reads"] if audit is not None else times.get("config_reads")
            reads = module_read_record(configs, times.get("folder_scans"), times.get("content_reads"))
            if isinstance(reads.config_reads, RecordedConfigReads):
                module["config_reads"] = sorted(reads.config_reads.stems)
            if isinstance(reads.folder_scans, RecordedFolderScans):
                module["folder_scans"] = folder_scan_strings(reads.folder_scans)
            if isinstance(reads.content_reads, RecordedContentReads):
                module["content_reads"] = sorted(reads.content_reads.paths)
            if audit is not None:
                module["used_reads"] = audit["used_reads"]
            elif "used_reads" in times:
                module["used_reads"] = times["used_reads"]
            if "input_key" in times and valid_module_key(times["input_key"]):
                module["input_key"] = times["input_key"]
            module.update(tests_run=times["tests_run"], failures=times["failures"],
                          errors=times["errors"], skipped=times["skipped"], tests_s=times["tests_s"],
                          tests=kept_tests(times, slow_test_s))
        modules.append(module)
    return modules


def _report_record_error(message: str, error: BaseException) -> None:
    detail = " ".join(str(error).splitlines())
    with suppress(OSError, ValueError):
        print(f"{message}: {detail}", file=sys.stderr, flush=True)


def report_not_written(error: BaseException, *, record_name: str = "gate run") -> None:
    """Report a failed record on one line."""
    _report_record_error(f"{record_name} not written", error)


def validate_attempts(modules: Sequence[ModuleRun], executions: Sequence[Execution]) -> None:
    """Check the identity of each attempt before pairing its log with a record."""
    if len(modules) != len(executions):
        raise ValueError("The buildlog record names different attempts")
    attempts: dict[tuple[str, str], int] = {}
    for module, job in zip(modules, executions, strict=True):
        key = job.suite, job.module
        attempt = attempts.get(key, 0) + 1
        attempts[key] = attempt
        if (module["suite"] != job.suite or module["module"] != job.module or module["attempt"] != attempt
                or module["status"] != job.status or module["restart"] != job.restart):
            raise ValueError("The buildlog record names different attempts")


def keep_failure_logs(record_id: str, host: str, epoch: float, modules: Sequence[ModuleRun],
                      executions: Sequence[Execution]) -> None:
    """Keep each failed attempt under the host that recorded the gate."""
    from scripts.buildlog import record

    for module, job in zip(modules, executions, strict=True):
        module["log"] = ""
        if job.stop_reason:
            module["stop_reason"] = job.stop_reason
    failures = [(module, job) for module, job in zip(modules, executions, strict=True)
                if job.status != 0 and not job.restart]
    if failures:
        limit = conf.read("test_times").whole("gate_failure_log_kib") * 1024
        for module, job in failures:
            data = job.output.encode("utf-8")
            cut = max(0, len(data) - limit)
            kept = f"Cut {cut} bytes from the start of this output.\n".encode("utf-8") + data[-limit:]
            key = json.dumps((module["suite"], module["module"], module["attempt"])).encode("utf-8")
            name = f"{record_id}-{hashlib.sha256(key).hexdigest()}"
            try:
                module["log"] = record.keep_log(kept, host, epoch, name)
            except Exception as error:
                report_not_written(error)


def write_gate_run(run: GateRun, executions: Sequence[Execution]) -> None:
    """Append one gate record without failing the caller."""
    row_written = False
    try:
        from scripts.buildlog import record, store

        epoch = time.time()
        host = store.host_name()
        entry: GateRunRecord = {"kind": "gate_run", "v": record.RECORD_VERSION,
                                "id": record.new_id(host, epoch), "host": host, **run,
                                "tests_run": sum(module["tests_run"] for module in run["modules"])}
        keep_failure_logs(entry["id"], host, epoch, run["modules"], executions)
        path = store.host_file(host, epoch)
        row = row_with_kept_read_sets(cast(Mapping[str, object], entry), path.parent)
        with store.locked_append(path) as handle:
            store.append_locked(handle, row)
            row_written = True
    except Exception as error:
        if row_written:
            _report_record_error("gate run sync failed", error)
            return
        report_not_written(error)
        if "pid" in run and "suite_folders" in run and run["suite_folders"] and "end" in run:
            end: GateFolderEnd = {"pid": run["pid"], "suite_folders": run["suite_folders"], "end": run["end"]}
            if "process_start" in run:
                end["process_start"] = run["process_start"]
            if "boot_id" in run:
                end["boot_id"] = run["boot_id"]
            write_gate_folder_event(end, report_failure=False)


def module_failed_after(connection: sqlite3.Connection, tree: str, since: datetime) -> bool:
    """Check the build log index for a test module failure on this tree after the pass.

    A failure outside a gate timing record, or a clean-tree gate run that ended later with a red module,
    counts. stop_counts names the stops that count. A hold restart and the type check do not count.
    """
    stamp = since.astimezone(UTC).isoformat()
    return connection.execute(
        """SELECT 1 FROM module_pass_invalidations
           WHERE tree = :tree AND julianday(at) > julianday(:since)
           UNION ALL
           SELECT 1 FROM gate_runs AS run JOIN gate_modules AS module ON module.run_id = run.id
           WHERE run.tree = :tree AND run.dirty = 0 AND julianday(run.ended_at) > julianday(:since)
             AND module.status != 0 AND coalesce(module.restart, '') = ''
             AND (coalesce(module.stop_reason, '') IN ('', 'tripwire', 'memory limit') OR module.stop_reason LIKE 'killed:%')
             AND NOT (module.suite = :type_suite AND module.module = :type_module)
           LIMIT 1""",
        {"tree": tree, "since": stamp, "type_suite": TYPE_CHECK_JOB[0], "type_module": TYPE_CHECK_JOB[1]},
    ).fetchone() is not None


class PendingInvalidation(TypedDict):
    tree: str
    at: str
    modules: list[tuple[str, str]]


def _pending_invalidations_path() -> Path:
    from scripts.buildlog import store

    return store.root() / "pending-pass-invalidations.json"


def pending_invalidations() -> tuple[PendingInvalidation, ...] | None:
    """Read invalidations that the build log did not take; None when the file is unreadable, which stops all reuse."""
    try:
        data = cast(object, json.loads(_pending_invalidations_path().read_text()))
    except FileNotFoundError:
        return ()
    except (OSError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    pending: list[PendingInvalidation] = []
    for item in cast(list[object], data):
        if not isinstance(item, dict):
            return None
        entry = cast(dict[str, object], item)
        tree, at, modules = entry.get("tree"), entry.get("at"), entry.get("modules")
        if not isinstance(tree, str) or not isinstance(at, str) or not isinstance(modules, list):
            return None
        pairs: list[tuple[str, str]] = []
        for pair in cast(list[object], modules):
            if not isinstance(pair, list) or len(cast(list[object], pair)) != 2:
                return None
            suite, module = cast(list[object], pair)
            if not isinstance(suite, str) or not isinstance(module, str):
                return None
            pairs.append((suite, module))
        pending.append({"tree": tree, "at": at, "modules": pairs})
    return tuple(pending)


def _append_invalidation(entry: PendingInvalidation) -> None:
    from scripts.buildlog import record, store

    epoch = time.time()
    host = store.host_name()
    store.append_line(store.host_file(host, epoch), {
        "kind": "module_pass_invalidation", "v": record.RECORD_VERSION, "id": record.new_id(host, epoch),
        "tree": entry["tree"], "at": entry["at"],
        "modules": [{"suite": suite, "module": module} for suite, module in entry["modules"]],
    })


def flush_pending_invalidations() -> None:
    """Write each kept invalidation to the build log; the file goes when all are written."""
    pending = pending_invalidations()
    if not pending:
        return
    try:
        for entry in pending:
            _append_invalidation(entry)
        _pending_invalidations_path().unlink(missing_ok=True)
    except Exception as error:
        report_not_written(error, record_name="kept module pass invalidation")


def write_pass_invalidations(modules: Iterable[tuple[str, str]], *, tree: str = "", at: float | None = None) -> None:
    """Record failed or incomplete modules that have no timing record.

    When the build log write fails, the invalidation is kept in a file in the build log folder. A kept
    invalidation stops reuse of its modules, and of its tree, until a later write takes it.
    """
    failures = sorted(set(modules))
    if not failures:
        return
    entry: PendingInvalidation = {"tree": tree, "at": datetime.fromtimestamp(time.time() if at is None else at, UTC).isoformat(),
                                  "modules": failures}
    try:
        _append_invalidation(entry)
    except Exception as error:
        report_not_written(error, record_name="module pass invalidation")
        try:
            path = _pending_invalidations_path()
            kept = list(pending_invalidations() or ())
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, json.dumps([*kept, entry]))
        except OSError as kept_error:
            report_not_written(kept_error, record_name="kept module pass invalidation")


def write_gate_folder_event(event: GateFolderStart | GateFolderEnd, *, report_failure: bool = True) -> None:
    """Append a folder start or an end without timing history."""
    kind = "gate_folder_start" if "folder" in event else "gate_folder_end"
    try:
        from scripts.buildlog import record, store

        epoch = time.time()
        host = store.host_name()
        store.append_line(store.host_file(host, epoch), {
            "kind": kind, "v": record.RECORD_VERSION, "id": record.new_id(host, epoch),
            "host": host, "at": store.utc_iso(epoch), **event,
        })
    except Exception as error:
        if report_failure:
            report_not_written(error, record_name=kind)


@dataclass(frozen=True)
class _GateLeaseOwner:
    """Identify a process on one boot."""

    pid: int
    process_start: str
    boot_id: str


def _lease_owner(fields: Mapping[str, object]) -> _GateLeaseOwner | None:
    pid, start, boot = fields.get("pid"), fields.get("process_start"), fields.get("boot_id")
    if type(pid) is int and pid > 0 and isinstance(start, str) and start and isinstance(boot, str) and boot:
        return _GateLeaseOwner(pid, start, boot)
    return None


GateFolderOutcome = GateEnd | Literal["running", "killed", "no record"]


class GateFolderStatus(TypedDict):
    folder: str
    pid: int | None
    sha: NotRequired[str]
    step: NotRequired[str]
    end: GateFolderOutcome


class _FolderLogChanged(OSError):
    def __init__(self, path: Path) -> None:
        super().__init__(f"log changed during the read ({str(path)!r})")


def _folder_log_rows(path: Path) -> Iterator[dict[str, object]]:
    """Read the complete prefix of a log without holding a lock."""
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return
    with handle:
        descriptor = handle.fileno()
        before = os.fstat(descriptor)
        remaining = before.st_size
        # Log writers can cut the unfinished tail. Each observed newline protects its prefix.
        while remaining:
            offset = max(0, remaining - io.DEFAULT_BUFFER_SIZE)
            block = os.pread(descriptor, remaining - offset, offset)
            if len(block) != remaining - offset:
                raise _FolderLogChanged(path)
            if (newline := block.rfind(b"\n")) >= 0:
                remaining = offset + newline + 1
                break
            remaining = offset
        had_unfinished_tail = remaining < before.st_size
        while remaining:
            line = handle.readline(remaining)
            if not line.endswith(b"\n"):
                raise _FolderLogChanged(path)
            remaining -= len(line)
            try:
                row = cast(object, json.loads(line.decode("utf-8")))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(row, dict):
                yield cast(dict[str, object], row)
        try:
            named = path.stat()
        except FileNotFoundError as error:
            raise _FolderLogChanged(path) from error
        after = os.fstat(descriptor)
        if ((named.st_dev, named.st_ino) != (before.st_dev, before.st_ino)
                or min(named.st_size, after.st_size) < before.st_size
                or (had_unfinished_tail and after.st_mtime_ns != before.st_mtime_ns)):
            raise _FolderLogChanged(path)


def _matches_leased_folder(folder: Path, fields: Mapping[str, object]) -> bool:
    device, inode = fields.get("device"), fields.get("inode")
    if type(device) is not int or type(inode) is not int:
        return False
    try:
        info = folder.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and (device, inode) == (info.st_dev, info.st_ino)


def gate_folder_status(root: Path) -> list[GateFolderStatus]:
    """Join direct suite folders to the local host log without changing either."""
    from scripts.buildlog import store
    from scripts.lib.build_folders import gate_folder_lease_fields

    root = root.expanduser().resolve()
    statuses: list[GateFolderStatus] = []
    candidates: dict[tuple[str, _GateLeaseOwner], GateFolderStatus] = {}
    for folder in sorted(root.iterdir()):
        if not folder.name.startswith(("g-", "t-")) or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            fields = gate_folder_lease_fields(folder, root)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            print(f"cannot read the lease for {folder}: {error}", file=sys.stderr)
            fields = {}
        pid = fields.get("pid")
        status: GateFolderStatus = {"folder": str(folder), "pid": pid if type(pid) is int else None, "end": "no record"}
        statuses.append(status)
        owner = _lease_owner(fields)
        if owner is not None and _matches_leased_folder(folder, fields):
            candidates[str(folder), owner] = status
    if not candidates:
        return statuses

    current_boot = ""
    with suppress(OSError, ValueError):
        current_boot = boot_identity()
    live: set[_GateLeaseOwner] = set()
    for owner in {owner for _, owner in candidates}:
        if owner.boot_id == current_boot:
            start = process_start(owner.pid)
            if isinstance(start, Started) and start.start == owner.process_start:
                live.add(owner)

    ends: dict[tuple[str, _GateLeaseOwner], GateEnd] = {}
    host_logs = store.root() / store.host_name()
    for path in sorted(host_logs.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9].jsonl")):
        for row in _folder_log_rows(path):
            kind = row.get("kind")
            if kind not in ("gate_folder_start", "gate_run", "gate_folder_end"):
                continue
            owner = _lease_owner(row)
            if owner is None:
                continue
            if kind == "gate_folder_start":
                folder, sha, step = row.get("folder"), row.get("sha"), row.get("step")
                if isinstance(folder, str) and isinstance(sha, str) and isinstance(step, str):
                    if (candidate := candidates.get((folder, owner))) is not None:
                        candidate.update(sha=sha, step=step)
            else:
                folders, end = row.get("suite_folders"), row.get("end")
                if isinstance(folders, list) and end in ("normal", "red", "sigterm"):
                    for folder in cast(list[object], folders):
                        if isinstance(folder, str) and (folder, owner) in candidates:
                            ends[folder, owner] = end
    for key, candidate in candidates.items():
        if "sha" not in candidate:
            continue
        if (end := ends.get(key)) is not None:
            candidate["end"] = end
            continue
        candidate["end"] = "running" if key[1] in live else "killed"
    return statuses


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Read suite folders and their gate outcomes.")
    _ = parser.add_argument("root", type=Path, help="suite parent")
    args = parser.parse_args(argv)
    try:
        for status in gate_folder_status(cast(Path, args.root)):
            print(json.dumps(status))
    except (OSError, ValueError) as error:
        print(f"gate folder status: {error}", file=sys.stderr)
        return 1
    return 0


class _NoHistoryFactor(Enum):
    EXTERNAL_DEADLINE = auto()


@dataclass(frozen=True)
class GateTimeLimit:
    """The deadline duration and the factor if gate history set it."""

    seconds: float
    # The factor does not change how two durations compare.
    history_factor: float | _NoHistoryFactor = field(default=_NoHistoryFactor.EXTERNAL_DEADLINE, compare=False)


@dataclass(frozen=True)
class NoGateTimeLimit:
    """No passing history supports a deadline for this run."""

    reason: str


@dataclass(frozen=True)
class ReadGateTimeLimit:
    """Read the local gate index before the run starts."""


READ_GATE_TIME_LIMIT: Final = ReadGateTimeLimit()


class _GateHistoryMedian:
    """Take the median of the selected wall times at their stored precision."""

    def __init__(self) -> None:
        self.walls: list[float] = []

    def step(self, wall_s: float) -> None:
        self.walls.append(float(wall_s))

    def finalize(self) -> float:
        return statistics.median(self.walls)


# The indexer copies the run's start time and ID into each module row.
_TARGETED_GATE_HISTORY_SQL = """WITH RECURSIVE requested AS MATERIALIZED (
    SELECT key AS position, json_extract(value, '$[0]') AS suite, json_extract(value, '$[1]') AS module
    FROM json_each(:keys)
), history(position, median) AS (
    VALUES (-1, 0.0)
    UNION ALL
    SELECT requested.position, (
        SELECT gate_history_median(wall_s) FROM (
            SELECT m.wall_s FROM gate_modules AS m
            CROSS JOIN gate_runs AS r ON r.id = m.run_id
            WHERE m.suite = requested.suite AND m.module = requested.module
              AND m.status = 0 AND m.restart = '' AND m.wall_s > 0
              AND r.vcpus = :vcpus AND r.status = 0 AND r.aborted = 0 AND r.selection != 'reused'
            ORDER BY m.started_at DESC, m.run_id DESC, m.attempt DESC LIMIT :count
        )
    )
    FROM history JOIN requested ON requested.position = history.position + 1
    WHERE history.median IS NOT NULL
)
SELECT position, median FROM history WHERE position >= 0"""


def history_time_limit(connection: sqlite3.Connection, vcpus: int, modules: Sequence[str],
                       jobs: int, targeted: bool) -> GateTimeLimit | NoGateTimeLimit:
    """Use passing records from the same vCPU count and the configured history size.

    A full run also matches the job count: a cloud host runs one job per vCPU, and a
    shared natedev run with the same vCPU count runs fewer jobs and takes longer.
    A full run counts only when it ran test modules: a run of the type check alone is shorter.
    """
    factor = conf.read("gate").number("gate_time_limit_factor")
    count = conf.read("test_times").whole("slowest.claude_commands.runs")
    if not targeted:
        walls = [float(row[0]) for row in cast(list[tuple[float]], connection.execute(
            """SELECT wall_s FROM gate_runs AS run
               WHERE vcpus = ? AND max_jobs = ? AND status = 0 AND aborted = 0
                 AND selection = 'full' AND step = 'gate' AND wall_s > 0 AND modules_run > 0
                 AND NOT EXISTS (SELECT 1 FROM gate_reused_modules AS reused WHERE reused.run_id = run.id)
               ORDER BY started_at DESC, id DESC LIMIT ?""", (vcpus, jobs, count)).fetchall())]
        if walls:
            return GateTimeLimit(factor * statistics.median(walls), factor)
        return NoGateTimeLimit(f"no passing full gate history for {vcpus} vCPUs at {jobs} jobs")
    names = [path.removeprefix("scripts/") for path in modules]
    keys = [name.split("/", 1) for name in names]
    # SQLite accepts a float result. The type stub permits only int here.
    connection.create_aggregate("gate_history_median", 1, _GateHistoryMedian)  # pyright: ignore[reportArgumentType]
    rows = dict(cast(list[tuple[int, float | None]], connection.execute(
        _TARGETED_GATE_HISTORY_SQL, {"vcpus": vcpus, "count": count, "keys": json.dumps(keys)}).fetchall()))
    medians: list[float] = []
    for position, name in enumerate(names):
        median = rows[position]
        if median is None:
            return NoGateTimeLimit(f"no passing module history for {name} on {vcpus} vCPUs")
        medians.append(median)
    if medians:
        return GateTimeLimit(factor * max(max(medians), sum(medians) / jobs), factor)
    return NoGateTimeLimit(f"no passing module history for {vcpus} vCPUs")


def used_reads_due(connection: sqlite3.Connection, day_start: datetime) -> bool:
    """Request used reads until a passing AWS merge gate records them today."""
    return connection.execute(
        """SELECT 1 FROM gate_runs AS run
           WHERE source = ? AND step = 'gate' AND selection = 'full' AND status = 0 AND aborted = 0
             AND modules_run > 0 AND started_at >= ?
             AND EXISTS (
                 SELECT 1 FROM gate_modules AS module
                 JOIN gate_read_sets AS reads ON reads.id = module.used_reads_set
                 WHERE module.run_id = run.id AND reads.value != '[]'
             ) LIMIT 1""",
        (CLOUD_GATE_SOURCE, day_start.astimezone(UTC).isoformat())).fetchone() is None


def has_recent_evidence(connection: sqlite3.Connection, cutoff: datetime) -> bool:
    """Check for a finished evidence run from the allowed start time."""
    return connection.execute(
        """SELECT 1 FROM gate_runs
           WHERE step = 'evidence-run' AND started_at >= ? AND ended_at >= started_at
             AND aborted = 0 AND status IN (0, 1) AND reason IS NOT 'time limit'
           LIMIT 1""",
        (cutoff.astimezone(UTC).isoformat(),)).fetchone() is not None


_MODULE_SECONDS_SQL = """SELECT requested.suite || '/' || requested.module, (
    SELECT gate_history_median(wall_s) FROM (
        SELECT m.wall_s FROM gate_modules AS m
        WHERE m.suite = requested.suite AND m.module = requested.module
          AND m.status = 0 AND m.restart = '' AND m.wall_s > 0 AND m.src LIKE :source
        ORDER BY m.started_at DESC, m.run_id DESC, m.attempt DESC LIMIT :count
    )
)
FROM (SELECT json_extract(value, '$[0]') AS suite, json_extract(value, '$[1]') AS module FROM json_each(:keys)) AS requested"""


def module_seconds(connection: sqlite3.Connection, modules: Sequence[str], place: str) -> dict[str, float]:
    """Give each module its median passing wall time from the runs of one build log place.

    The gate starts the slowest recorded module first. A module with no passing history is absent.
    """
    count = conf.read("test_times").whole("slowest.claude_commands.runs")
    keys = [path.removeprefix("scripts/").split("/", 1) for path in modules]
    # SQLite accepts a float result. The type stub permits only int here.
    connection.create_aggregate("gate_history_median", 1, _GateHistoryMedian)  # pyright: ignore[reportArgumentType]
    rows = cast(list[tuple[str, float | None]], connection.execute(
        _MODULE_SECONDS_SQL, {"source": f"{place}/%", "count": count, "keys": json.dumps(keys)}).fetchall())
    return {key: seconds for key, seconds in rows if seconds is not None}


if __name__ == "__main__":
    raise SystemExit(main())
