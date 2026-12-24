"""Estimate a step from the recorded build and memory history."""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import fcntl
import json
import math
import os
import re
import sqlite3
from typing import Callable, Literal, cast

from pathlib import Path


from scripts.aws_target import config as aws_config
from scripts.lib.cargo_output import CargoOutputRoots, CargoOutputUnavailable
from scripts.build_queue import progress_profile as progress
from scripts.build_queue.admission_records import (
    AdmissionPolicy,
    BuildHistoryGeneration,
    DevSizeHeadroom,
    ExpectedPeak,
    FailedPeakFloor,
    FirstProgramPeak,
    FreshTest,
    GIB,
    HeadroomRule,
    InferFromArgv,
    LegacyDevMultiplierHeadroom,
    MeasuredProgramPeak,
    MemoryConfig,
    NoBuildHistoryGeneration,
    NoFloor,
    NoHeadroom,
    ProgramProfile,
    ReleaseHeadroom,
    Repository,
    RepositoryIdentity,
    ShapeFallback,
    ShapeLargest,
    ShapeNeedBasis,
    ShapeRankedPeak,
    StepProfile,
    TestScope,
    UnknownRepository,
    read_memory_config,
    test_threads,
)

from scripts.lint.build_shape import (BuildShape, NoBuildShape, CompileCountUnknown, NoCratesCompiled,
    StepEvidence, build_shape, cargo_profile as read_cargo_profile, index_step_evidence, recorded_build_shape, step_index)
from scripts.lib.test_phase import TEST_STEPS
from scripts.buildlog import parse, record, repository, store
from scripts.buildlog import index as file_marks
from scripts.lib import conf
from scripts.production import land_runs

NIGHTLY_TYPE_DIRS = ("scripts",)
TYPE_PEAKS_FILE = "types_peak_mib.json"
MEMORY_PEAK_MARGIN = 1.2
# Node adds 192 MiB outside old space and starts with about 44 MiB of RSS.
TYPE_CHECK_OVERHEAD_MIB = 256

# 111 natedev filtered single-test runs with no recompilation in the 14 days
# to 2026-10-29 had anon p90 0.671 GiB and p95 0.784 GiB.
FILTERED_FLOOR = GIB

# On natedev, isolated hana nextest scopes had p90 anon / memory.peak 61%;
# clippy had 65%, so 0.65 covers the measured p90 process-memory share.
ANON_SHARE = 0.65

HISTORY_DAYS = 14

# Rows append when steps end. On 2026-11-15, 7 of 55,899 rows came late, by 19 minutes at most.
LATE_ROW_MARGIN = timedelta(days=1)

VERIFY_PACKAGE_PREDICATE = r"package\(([A-Za-z0-9_-]+)\)"

VERIFY_NAME_PREDICATE = r"test\([A-Za-z0-9_:]+\)"

VERIFY_NAME_UNION = rf"\(\s*{VERIFY_NAME_PREDICATE}(?:\s*\|\s*{VERIFY_NAME_PREDICATE})+\s*\)"

VERIFY_FILTER_SELECTION = re.compile(
    rf"\s*{VERIFY_PACKAGE_PREDICATE}\s*&\s*(?:{VERIFY_NAME_PREDICATE}|{VERIFY_NAME_UNION})\s*")

VERIFY_PACKAGE_SELECTION = re.compile(rf"\s*{VERIFY_PACKAGE_PREDICATE}\s*")

VERIFY_TEST_NAMES = re.compile(r"\btest\(([A-Za-z0-9_:]+)\)")

TEST_PREDICATE = re.compile(r"\btest\s*\(")

TEST_EXPRESSION_OPTIONS = {"-E", "--filter-expr", "--filterset"}

TEST_OPTION_VALUES = {"-p", "--package", "--manifest-path", "--target", "--target-dir", "--profile",
              "--features", "--test-threads", "-j", "--jobs", "--config-file", "--cargo-profile",
              "--bin", "--example", "--test", "--bench", "--show-progress", "--status-level", "--final-status-level",
              "--failure-output", "--success-output", "--color", "--message-format", "--retries",
              "--archive-file", "--workspace-remap", "--partition", "-F", "--exclude", "-P",
              "--run-ignored", "-Z", "--no-tests", "--max-fail", "--tool-config-file", "--test-group"}


def filter_set(names: Iterable[str]) -> tuple[str, ...]:
    """Use one sorted key for each set of test filters."""
    return tuple(sorted(set(names)))


@dataclass(frozen=True)
class PackageTestSelection:
    package: str
    filters: tuple[str, ...]


@dataclass(frozen=True)
class BroadTestSelection:
    pass


def filter_expressions(argv: list[str]) -> list[str]:
    expressions: list[str] = []
    arguments = iter(argv)
    for word in arguments:
        if word in TEST_EXPRESSION_OPTIONS:
            expressions.append(next(arguments, ""))
        elif word.startswith(("--filter-expr=", "--filterset=")):
            expressions.append(word.split("=", 1)[1])
        elif word.startswith("-E") and len(word) > 2:
            expressions.append(word[2:].removeprefix("="))
    return expressions


def _verify_test_selection(argv: list[str], scope: TestScope) -> PackageTestSelection | BroadTestSelection:
    """Recognize the whole positive expression verify emits, never its fragments."""
    expressions = filter_expressions(argv)
    if len(expressions) != 1:
        return BroadTestSelection()
    match = VERIFY_FILTER_SELECTION.fullmatch(expressions[0])
    if match:
        names = cast(list[str], VERIFY_TEST_NAMES.findall(expressions[0]))
        return PackageTestSelection(match.group(1), filter_set(names))
    # Full package runs retain their package metadata, without an exact filter set.
    match = VERIFY_PACKAGE_SELECTION.fullmatch(expressions[0])
    if match and scope == "full":
        return PackageTestSelection(match.group(1), ())
    return BroadTestSelection()


def _test_scope(argv: list[str], step: str) -> TestScope:
    words = argv[argv.index(step) + 1:]
    if step == "nextest" and words and words[0] in ("run", "list"):
        words = words[1:]
    arguments = iter(words)
    for word in arguments:
        option = word.split("=", 1)[0]
        if option in ("--skip", "--exact"):
            return "filtered"
        if option in TEST_EXPRESSION_OPTIONS or word.startswith("-E"):
            expression = (word[2:].removeprefix("=") if word.startswith("-E") and len(word) > 2 else
                          word.split("=", 1)[1] if "=" in word else next(arguments, ""))
            if TEST_PREDICATE.search(expression):
                return "filtered"
        elif option == "--run-ignored":
            value = word.split("=", 1)[1] if "=" in word else next(arguments, "")
            if value == "only":
                return "filtered"
        elif word in TEST_OPTION_VALUES:
            _ = next(arguments, "")
        elif not word.startswith("-"):
            return "filtered"
    return "full"


CheckTargets = Literal["all-targets", "named"]
"""The Cargo targets of a check: every target, or the targets its flags name."""


def check_targets(argv: Sequence[str]) -> CheckTargets:
    """Keep all-target check history apart, because test code raises its peak."""
    return "all-targets" if "--all-targets" in argv else "named"


def same_check_targets(arguments: Sequence[str], targets: CheckTargets) -> bool:
    """A check peak without recorded arguments has unknown targets and matches no request."""
    return bool(arguments) and check_targets(arguments) == targets


def test_selection(argv: Sequence[str]) -> HistorySelection:
    """Read the package, scope and canonical filters with one command parse."""
    words = list(argv)
    step = parse.step_name(words)
    scope = _test_scope(words, step) if step in TEST_STEPS else "full"
    selection = _verify_test_selection(words, scope)
    package = selection.package if isinstance(selection, PackageTestSelection) else ""
    filters = selection.filters if isinstance(selection, PackageTestSelection) else ()
    if step in ("check", "build"):
        packages: list[str] = []
        arguments = iter(words)
        for word in arguments:
            if word in ("-p", "--package"):
                packages.append(next(arguments, ""))
            elif word.startswith("--package="):
                packages.append(word.split("=", 1)[1])
            elif word.startswith("-p") and len(word) > 2:
                packages.append(word[2:])
        selected = set(packages)
        package = selected.pop() if len(selected) == 1 else ""
    return HistorySelection(package, scope, filters)


def verify_test_selection(argv: list[str]) -> PackageTestSelection | BroadTestSelection:
    """Recognize the whole positive expression that verify emits."""
    return _verify_test_selection(argv, test_selection(argv).scope)



def test_filters(argv: list[str]) -> tuple[str, ...]:
    """Return the canonical filters of a verify test selection."""
    return test_selection(argv).filters


def test_package(argv: list[str]) -> str:
    """Return one test or compile package, or an empty string."""
    return test_selection(argv).package


def test_scope(argv: list[str]) -> TestScope:
    """Keep test selection separate from package, target and execution options."""
    return test_selection(argv).scope


def test_cargo_profile(argv: Sequence[str]) -> str:
    """Return the Cargo build profile of a test command, or an empty string when the command proves none.

    The --profile option of nextest selects a nextest profile. Its Cargo profile is --cargo-profile.
    """
    words = parse.command_words(list(argv))
    step = parse.step_name(words)
    if step not in TEST_STEPS:
        return ""
    try:
        profile = read_cargo_profile(["--release" if word == "-r" else word for word in words],
                                     "--cargo-profile" if step == "nextest" else "--profile")
    except ValueError:
        return ""
    # Without a profile flag, Cargo builds tests with its test profile, which is the dev build.
    return "dev" if profile == "test" else profile


def history_cargo_profile(item: Mapping[str, object], arguments: Sequence[str]) -> str:
    """Keep the recorded profile of a test row, or recover it from the saved arguments."""
    recorded = item.get("cargo_profile")
    return recorded if isinstance(recorded, str) and recorded else test_cargo_profile(arguments)


@dataclass(frozen=True)
class NormalTestHistory:
    """The test rows that no evidence shows to be release runs."""


@dataclass(frozen=True)
class ReleaseTestHistory:
    """The finished or the stopped test rows of release runs, and the need of a run that has no such row."""
    runs: Literal["finished", "stopped"]
    first_need: ExpectedPeak


NORMAL_TEST_HISTORY = NormalTestHistory()

TestHistory = NormalTestHistory | ReleaseTestHistory

# The nextest exit statuses of a run that ran its tests: all passed, or some failed.
# Cargo test gives 101 for a failed test and for a compile error, so 101 does not prove that the tests ran.
TESTS_RAN_STATUSES = (0, 100)


def release_runs(profile: str, status: object) -> Literal["finished", "stopped", "not_release"]:
    """Tell which release history holds a test row.

    A release run without a status that proves its tests ran is a stopped run. Its peak is only a lower limit.
    """
    if profile != "release":
        return "not_release"
    return "finished" if status in TESTS_RAN_STATUSES else "stopped"


def in_test_history(profile: str, status: object, tests: TestHistory) -> bool:
    """Keep the finished release rows, the stopped release rows and all other test rows apart."""
    return release_runs(profile, status) == (tests.runs if isinstance(tests, ReleaseTestHistory) else "not_release")


def release_need_bytes(normal: int, config: MemoryConfig) -> int:
    """Add the release headroom to the normal need of a test run without release history."""
    return shape_headroom_bytes(normal, ReleaseHeadroom(config.release_headroom))


@dataclass(frozen=True)
class Completed:
    pass


@dataclass(frozen=True)
class Failed:
    pass


@dataclass(frozen=True)
class Killed:
    pass


@dataclass(frozen=True)
class OwnerGone:
    pass


@dataclass(frozen=True)
class HandedOff:
    """The grant only held the place until the command sent its own first step; no step ended."""


@dataclass(frozen=True)
class OutcomeNotRecorded:
    pass

FinalOutcome = Completed | Failed | Killed | OwnerGone | HandedOff

HistoryOutcome = FinalOutcome | OutcomeNotRecorded

NO_BUILD_SHAPE = NoBuildShape()

NO_STEP_EVIDENCE = StepEvidence(NO_BUILD_SHAPE, CompileCountUnknown())


@dataclass(frozen=True)
class HistoryWindow:
    """Rows of one host and one of these names that ended at or after `start`."""
    host: str
    names: tuple[str, ...]
    start: datetime


@dataclass(frozen=True)
class AllHistoryRows:
    pass


ALL_HISTORY_ROWS = AllHistoryRows()


def anonymous_history_rows(path: Path, window: HistoryWindow | AllHistoryRows = ALL_HISTORY_ROWS
                           ) -> Iterator[dict[str, object]]:
    """Read complete anonymous-history rows under a shared lock; a window decodes only rows that can be in it."""
    if isinstance(window, AllHistoryRows):
        return store.locked_rows(path)
    earliest = window.start - LATE_ROW_MARGIN

    def reached(row: dict[str, object]) -> bool:
        ended = row.get("ended_at")
        try:
            return not isinstance(ended, str) or datetime.fromisoformat(ended) >= earliest
        except (ValueError, TypeError):
            return True

    # An ASCII name has one JSON spelling, so a row without it cannot match.
    host = json.dumps(window.host).encode()
    names = tuple(json.dumps(name).encode() for name in window.names)
    exact = window.host.isascii() and all(name.isascii() for name in window.names)

    def may_match(line: bytes) -> bool:
        return not exact or (host in line and any(name in line for name in names))

    return store.locked_rows_in_order(path, reached, may_match)


@dataclass(frozen=True)
class AllFolders:
    """The program history holds rows of every folder."""


ALL_FOLDERS = AllFolders()


def program_history_folder(profile: ProgramProfile) -> Path | AllFolders:
    """A GPU trial build reads only the builds of GPU trials, never the Cargo builds of a repository."""
    for trials in (aws_config.gpu_trial_build_folder(), aws_config.gpu_trial_root()):
        if Path(profile.worktree).is_relative_to(trials):
            return trials
    return ALL_FOLDERS


def read_measures(path: Path) -> dict[str, float]:
    try:
        value = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {key: float(measure) for key, measure in cast(dict[object, object], value).items()
            if isinstance(key, str) and isinstance(measure, (int, float)) and measure >= 0}


def type_check_reservation_mib(heap_mib: int, recorded_mib: float) -> float:
    """Reserve the configured heap with overhead or the recorded peak with margin."""
    return max(float(heap_mib + TYPE_CHECK_OVERHEAD_MIB), recorded_mib * MEMORY_PEAK_MARGIN)


def gate_type_reservation_bytes(argv: list[str]) -> int:
    """Read the type reservation for a gate that declares type directories."""
    if "--type-dirs" not in argv:
        return 0
    directories: list[str] = []
    for directory in argv[argv.index("--type-dirs") + 1:]:
        if directory.startswith("-"):
            break
        directories.append(directory)
    if not directories:
        return 0
    heap_mib = conf.read("gate").whole("type_checker_heap_mib")
    peaks = read_measures(land_runs.state_dir() / TYPE_PEAKS_FILE)
    return math.ceil(type_check_reservation_mib(heap_mib, peaks.get(" ".join(directories), 0.0)) * (GIB // 1024))


def program_peak_estimate(program: str, host: str, now: datetime, root: Path,
                          first_peak_bytes: int, *,
                          share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE,
                          folder: Path | AllFolders = ALL_FOLDERS
                          ) -> MeasuredProgramPeak | FirstProgramPeak:
    """Read one program's peak history, without using cargo estimates."""
    cutoff = now - timedelta(days=HISTORY_DAYS)
    peaks: list[int] = []
    for row in anonymous_history_rows(root / "admission/anon_peaks.jsonl",
                                      window=HistoryWindow(host, (program,), cutoff)):
        try:
            if row.get("host") != host or row.get("step") != program:
                continue
            worktree = row.get("worktree")
            if isinstance(folder, Path) and not (isinstance(worktree, str) and Path(worktree).is_relative_to(folder)):
                continue
            peak, ended = row.get("anon_peak_bytes"), row.get("ended_at")
            if not isinstance(peak, int) or peak <= 0 or not isinstance(ended, str):
                continue
            if cutoff <= datetime.fromisoformat(ended.replace("Z", "+00:00")) <= now:
                peaks.append(peak)
        except (ValueError, TypeError, AttributeError):
            continue
    return MeasuredProgramPeak(percentile(peaks, share_percent=share_percent), len(peaks)) if peaks else FirstProgramPeak(first_peak_bytes)


def memory_config() -> MemoryConfig:
    return read_memory_config()


def percentile(values: list[int], *,
               share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE) -> int:
    return progress.ranked_peak(values, 1, share_percent=share_percent)


def expected_peak(repository: Repository, step: str, host: str, now: datetime, root: Path,
                  test_threads: int | None = None, *, scope: TestScope = "full",
                  filters: tuple[str, ...] = (), package: str = "",
                  targets: CheckTargets = "named",
                  fresh: bool = False,
                  shape: BuildShape | NoBuildShape = NO_BUILD_SHAPE,
                  cargo_profile: str = "",
                  first_peak_bytes: int,
                  share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE) -> ExpectedPeak:
    """Read the history once and select a fresh or compile promise.

    A release test run reads only release test rows. Without such a row, it uses the normal need with the release headroom.
    The finished rows set its need. The stopped rows can only raise that need.
    """
    if step == "build":
        return build_expected_peak(repository, shape, host, now, root, first_peak_bytes, share_percent=share_percent)
    release = step in TEST_STEPS and cargo_profile == "release"
    if isinstance(repository, UnknownRepository):
        return ExpectedPeak(release_need_bytes(first_peak_bytes, memory_config()) if release else first_peak_bytes,
                            "fallback", 0)
    filters = filter_set(filters)
    filtered = scope == "filtered" and bool(package)
    steps = filtered_steps(step) if filtered else (step,)
    history = read_estimate_history(root, host, steps, now)

    def fresh_peak(tests: TestHistory) -> ExpectedPeak | NoFreshHistory:
        if fresh and step == "nextest" and package:
            return fresh_test_peak(repository, step, host, now, root, test_threads,
                                   scope, filters, package, history, tests=tests, share_percent=share_percent)
        return NoFreshHistory()

    def compile_peak(tests: TestHistory) -> ExpectedPeak:
        if filtered:
            return filtered_history_peak(repository, step, host, now, root, test_threads,
                                         filters, package, history, tests=tests, share_percent=share_percent)
        return full_history_peak(repository, step, host, now, root, test_threads,
                                 scope, package, first_peak_bytes, history, targets=targets,
                                 tests=tests, share_percent=share_percent)

    normal = fresh_peak(NORMAL_TEST_HISTORY)
    if isinstance(normal, NoFreshHistory):
        normal = compile_peak(NORMAL_TEST_HISTORY)
    if not release:
        return normal
    finished_rows = ReleaseTestHistory(
        "finished", replace(normal, bytes=release_need_bytes(normal.bytes, memory_config())))
    fresh_finished = fresh_peak(finished_rows)
    finished = fresh_finished if isinstance(fresh_finished, ExpectedPeak) else compile_peak(finished_rows)
    stopped_rows = ReleaseTestHistory("stopped", finished)
    stopped = fresh_peak(stopped_rows)
    if isinstance(stopped, NoFreshHistory):
        # Finished fresh rows show the need without a compile, so the compile peak of a stopped run does not apply.
        stopped = finished if isinstance(fresh_finished, ExpectedPeak) else compile_peak(stopped_rows)
    return max(finished, stopped, key=lambda peak: peak.bytes)


def full_history_peak(repository: RepositoryIdentity, step: str, host: str, now: datetime,
                      root: Path, test_threads: int | None, scope: TestScope,
                      package: str, first_peak_bytes: int, history: EstimateHistory, *,
                      targets: CheckTargets = "named",
                      tests: TestHistory = NORMAL_TEST_HISTORY,
                      share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE) -> ExpectedPeak:
    """Use repository peaks, indexed peaks, then pooled peaks for full runs.

    Full test requests with a package recover missing selection fields from
    indexed arguments. Other requests keep the recorded scope rule.
    A check uses only the peaks of checks with the same targets.
    A release test run does not use pooled peaks, because other repositories have few release rows.
    The gate pools test widths. `test_threads` selects one width for reports.
    """
    cutoff = store.utc_iso((now - timedelta(days=HISTORY_DAYS)).timestamp())
    before = store.utc_iso(now.timestamp())
    rows: list[dict[str, object]] = []
    for item, evidence in compiling_history(history)[step]:
        if step in TEST_STEPS and not in_test_history(history_cargo_profile(item, evidence.arguments),
                                                      item.get("status"), tests):
            continue
        if package and step in TEST_STEPS:
            selection = history_selection(item, evidence)
            if selection.package != package or selection.scope != scope:
                continue
        elif item.get("test_scope", "full") != scope:
            continue
        if step == "check" and not same_check_targets(evidence.arguments, targets):
            continue
        if (test_threads is None or item.get("test_threads") == test_threads) and (
                item.get("repo_identity") or item.get("repo") not in GENERIC_REPO_NAMES):
            rows.append(item)
    measured = [int(cast(int, item["anon_peak_bytes"]))
                for item in repository_history(rows, repository)]
    pooled = ([] if isinstance(tests, ReleaseTestHistory)
              else [int(cast(int, item["anon_peak_bytes"])) for item in rows])
    if len(measured) >= 5:
        return ExpectedPeak(percentile(measured, share_percent=share_percent), "measured", len(measured))
    peaks: list[int] = []
    if repository.legacy_name:
        try:
            with step_index(file_marks.read_path_in(root)) as (connection, columns):
                argv_column = "argv" if "argv" in columns else "NULL"
                status_column = "status" if "status" in columns else "NULL"
                compile_clause = " AND crates_compiled > 0" if "crates_compiled" in columns else ""
                indexed = cast(list[tuple[int, str | None, int | None]], connection.execute(
                    f"SELECT peak_mem_bytes, {argv_column}, {status_column} FROM steps WHERE host=? AND repo=? AND step=? "
                    + "AND started_at>=? AND started_at<? AND peak_mem_bytes>0" + compile_clause,
                    (host, repository.legacy_name, step, cutoff, before),
                ).fetchall())
                for value, raw_argv, status in indexed:
                    arguments = history_arguments(raw_argv)
                    selection = test_selection(arguments)
                    if (selection.scope == scope
                            and (step not in TEST_STEPS or in_test_history(
                                test_cargo_profile(arguments), status, tests))
                            and (step not in TEST_STEPS or not package or selection.package == package)
                            and (step != "check" or same_check_targets(arguments, targets))):
                        peaks.append(value)
        except (OSError, sqlite3.Error):
            pass
    if len(peaks) >= 5:
        return ExpectedPeak(int(percentile(peaks, share_percent=share_percent) * ANON_SHARE), "buildlog", len(peaks))
    if measured:
        peak = max(measured)
        if len(pooled) >= 5:
            peak = min(peak, percentile(pooled, share_percent=share_percent))
        return ExpectedPeak(peak, "measured", len(measured))
    if peaks:
        peak = int(max(peaks) * ANON_SHARE)
        if len(pooled) >= 5:
            peak = min(peak, percentile(pooled, share_percent=share_percent))
        return ExpectedPeak(peak, "buildlog", len(peaks))
    if isinstance(tests, ReleaseTestHistory):
        return tests.first_need
    if len(pooled) >= 5:
        return ExpectedPeak(percentile(pooled, share_percent=share_percent), "pooled", len(pooled))
    return ExpectedPeak(first_peak_bytes, "fallback", 0)


def repository_history(rows: Sequence[dict[str, object]],
                       repository: RepositoryIdentity) -> list[dict[str, object]]:
    """Use legacy rows only while the keyed history has fewer than five rows."""
    keyed = [row for row in rows if row.get("repo_identity") == repository.key]
    if len(keyed) >= 5:
        return keyed
    return [row for row in rows if history_matches_repository(row, repository)]


@dataclass(frozen=True)
class HistorySelection:
    package: str
    scope: TestScope
    filters: tuple[str, ...]


def history_selection(item: Mapping[str, object], evidence: StepEvidence) -> HistorySelection:
    """Keep recorded fields and recover missing fields from test arguments."""
    recovered = (test_selection(evidence.arguments)
                 if evidence.arguments and any(key not in item for key in ("package", "test_scope", "filters"))
                 else HistorySelection("", "full", ()))
    package = item.get("package", recovered.package)
    scope = item.get("test_scope", recovered.scope)
    names = item.get("filters", recovered.filters)
    filters = (filter_set(cast(Sequence[str], names))
               if isinstance(names, (list, tuple))
               and all(isinstance(name, str) for name in cast(Sequence[object], names)) else ())
    return HistorySelection(package if isinstance(package, str) else "",
                            "filtered" if scope == "filtered" else "full", filters)


@dataclass(frozen=True)
class EstimateHistory:
    root: Path
    host: str
    now: datetime
    steps: tuple[str, ...]
    include_current_end: bool
    rows: Mapping[str, list[dict[str, object]]]


def read_estimate_history(root: Path, host: str, steps: tuple[str, ...], now: datetime, *,
                          include_current_end: bool = False) -> EstimateHistory:
    """Decode the history once and group usable peaks in the completion window."""
    cutoff = now - timedelta(days=HISTORY_DAYS)
    rows: dict[str, list[dict[str, object]]] = {step: [] for step in steps}
    try:
        for item in anonymous_history_rows(root / "admission/anon_peaks.jsonl",
                                           window=HistoryWindow(host, steps, cutoff)):
            step = item.get("step")
            if item.get("host") != host or not isinstance(step, str) or step not in rows:
                continue
            try:
                ended_at = datetime.fromisoformat(str(item.get("ended_at", "")))
                peak = item.get("anon_peak_bytes")
                in_window = cutoff <= ended_at and (ended_at <= now if include_current_end else ended_at < now)
                if (in_window and isinstance(peak, int)
                        and not isinstance(peak, bool) and peak > 0):
                    rows[step].append(item)
            except (ValueError, TypeError):
                continue
    except OSError:
        pass
    return EstimateHistory(root, host, now, steps, include_current_end, rows)


def compiling_history(history: EstimateHistory, *, include_build_arguments: bool = False
                      ) -> dict[str, list[tuple[dict[str, object], StepEvidence]]]:
    """Join the requested steps once and exclude only known zero-compile peaks."""
    call_ids = tuple({call_id for step in history.steps for item in history.rows.get(step, [])
                      if isinstance(call_id := item.get("call_id"), str) and call_id})
    evidence = index_step_evidence(file_marks.read_path_in(history.root), history.host,
                                   history.steps, call_ids, history.now,
                                   include_build_arguments=include_build_arguments)
    peaks: dict[str, list[tuple[dict[str, object], StepEvidence]]] = {step: [] for step in history.steps}
    for step in history.steps:
        for item in history.rows.get(step, []):
            joined = evidence.get((str(item.get("call_id", "")), step), NO_STEP_EVIDENCE)
            if not isinstance(joined.compilation, NoCratesCompiled):
                peaks[step].append((item, joined))
    return peaks


@dataclass(frozen=True)
class BuildPeak:
    shape: BuildShape
    peak: int
    ended_at: datetime
    need: int
    outcome: HistoryOutcome


def history_outcome(raw: object) -> HistoryOutcome:
    match raw:
        case "completed":
            return Completed()
        case "failed":
            return Failed()
        case "killed":
            return Killed()
        case "owner_gone":
            return OwnerGone()
        case _:
            return OutcomeNotRecorded()


def history_matches_repository(row: Mapping[str, object], repository: Repository) -> bool:
    return isinstance(repository, RepositoryIdentity) and (
        row.get("repo_identity") == repository.key
        or (not row.get("repo_identity") and bool(repository.legacy_name)
            and row.get("repo") == repository.legacy_name))


def build_peaks(repository: RepositoryIdentity, host: str, now: datetime, root: Path) -> list[BuildPeak]:
    """Keep compile peaks and resolve each shape from its recorded evidence."""
    history = compiling_history(read_estimate_history(root, host, ("build",), now, include_current_end=True))["build"]
    shaped: dict[BuildShape, list[dict[str, object]]] = {}
    for item, evidence in history:
        shape = recorded_build_shape(item["shape"]) if "shape" in item else evidence.shape
        if isinstance(shape, BuildShape):
            shaped.setdefault(shape, []).append(item)
    peaks: list[BuildPeak] = []
    for shape, rows in shaped.items():
        for item in repository_history(rows, repository):
            need = item.get("need")
            peaks.append(BuildPeak(shape, cast(int, item["anon_peak_bytes"]),
                                   datetime.fromisoformat(str(item["ended_at"])),
                                   need if isinstance(need, int) and need > 0 else 0,
                                   history_outcome(item.get("outcome"))))
    return peaks


def shape_headroom_bytes(base: int, rule: HeadroomRule) -> int:
    """Apply the recorded headroom rule to the same-shape base."""
    if isinstance(rule, DevSizeHeadroom):
        return math.ceil(base * rule.factor + rule.margin_bytes)
    if isinstance(rule, (ReleaseHeadroom, LegacyDevMultiplierHeadroom)):
        return math.ceil(base * rule.factor)
    return base


def build_expected_peak(repository: Repository, shape: BuildShape | NoBuildShape,
                        host: str, now: datetime, root: Path, first_peak_bytes: int, *,
                        share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE) -> ExpectedPeak:
    rows = build_peaks(repository, host, now, root) if isinstance(repository, RepositoryIdentity) else []
    same = [row for row in rows if row.shape == shape]
    floor: FailedPeakFloor | NoFloor = NoFloor()
    failures = [row for row in same if not isinstance(row.outcome, OutcomeNotRecorded)
                and (isinstance(row.outcome, (Killed, OwnerGone)) or (row.need > 0 and row.peak > row.need))]
    if failures:
        newest = max(failures, key=lambda row: row.ended_at)
        floor = FailedPeakFloor(newest.peak, store.utc_iso(newest.ended_at.timestamp()))
    count = len(same)
    if count >= 10:
        selected_share = progress.peak_share_percent(share_percent)
        base = percentile([row.peak for row in same], share_percent=selected_share)
        basis: ShapeNeedBasis = ShapeRankedPeak(count, selected_share)
    elif same:
        base = max(row.peak for row in same)
        basis = ShapeLargest(count)
    else:
        base = max([first_peak_bytes, *(row.peak for row in rows
                               if isinstance(shape, BuildShape) and row.shape.profile == shape.profile)])
        basis = ShapeFallback()
    if isinstance(basis, (ShapeRankedPeak, ShapeLargest)):
        if isinstance(floor, FailedPeakFloor):
            base = max(base, floor.peak)
        factor: HeadroomRule = NoHeadroom()
        if isinstance(shape, BuildShape):
            config = memory_config()
            if shape.profile == "release":
                factor = ReleaseHeadroom(config.release_headroom)
            elif shape.profile == "dev":
                factor = DevSizeHeadroom(config.dev_size_factor, config.dev_size_margin_bytes)
        uncapped = shape_headroom_bytes(base, factor)
        basis = replace(basis, floor=floor, factor=factor)
    else:
        uncapped = base
    return ExpectedPeak(uncapped, "shape", count, basis)


def history_arguments(raw: object) -> list[str]:
    """Decode indexed or canonical argv; absent arguments prove no selection."""
    if isinstance(raw, list):
        return [word for word in cast(list[object], raw) if isinstance(word, str)]
    if not isinstance(raw, str):
        return []
    try:
        decoded = cast(object, json.loads(raw))
        if isinstance(decoded, list):
            return [word for word in cast(list[object], decoded) if isinstance(word, str)]
    except (ValueError, TypeError):
        pass
    return []


@dataclass(frozen=True)
class NextestHistory:
    """The nextest rows of one repository: the normal rows and the finished release rows."""
    normal: tuple[dict[str, object], ...]
    release: tuple[dict[str, object], ...]


def nextest_history(path: Path, host: str, repository_key: object, now: datetime) -> NextestHistory:
    """Read the rows in the history window. The index supplies the arguments of rows without a profile.

    A stopped release run can end early in its test phase, so its row is left out.
    """
    window = HistoryWindow(host, ("nextest",), now - timedelta(days=HISTORY_DAYS))
    rows = [item for item in anonymous_history_rows(path, window=window) if item.get("host") == host
            and item.get("step") == "nextest" and item.get("repo_identity") == repository_key]
    call_ids = tuple({call_id for item in rows if "cargo_profile" not in item
                      and isinstance(call_id := item.get("call_id"), str) and call_id})
    evidence = index_step_evidence(file_marks.read_path_in(path.parent.parent), host, ("nextest",), call_ids, now)
    normal: list[dict[str, object]] = []
    release: list[dict[str, object]] = []
    for item in rows:
        arguments = evidence.get((str(item.get("call_id", "")), "nextest"), NO_STEP_EVIDENCE).arguments
        runs = release_runs(history_cargo_profile(item, arguments), item.get("status"))
        if runs == "finished":
            release.append(item)
        elif runs == "not_release":
            normal.append(item)
    return NextestHistory(tuple(normal), tuple(release))


def filtered_steps(step: str) -> tuple[str, ...]:
    """Read the requested step and the compile fallback steps without repeats."""
    return tuple(dict.fromkeys((step, "check", "build")))


def compile_history_selection(recorded_package: object, arguments: Sequence[str]) -> HistorySelection:
    """Use the recorded compile package or recover it from the arguments."""
    package = (recorded_package if isinstance(recorded_package, str) and recorded_package
               else test_selection(arguments).package)
    return HistorySelection(package, "full", ())


def filtered_history_peak(repository: RepositoryIdentity, step: str, host: str, now: datetime,
                          root: Path, width: int | None, filters: tuple[str, ...],
                          package: str, history: EstimateHistory, *,
                          tests: TestHistory = NORMAL_TEST_HISTORY,
                          share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE) -> ExpectedPeak:
    """Use the larger exact-filter and package ranked anonymous peak.

    Recorded selection fields take priority. Indexed arguments supply missing
    selection fields. Indexed peaks cover missing filtered history.
    Nextest can then use workspace history. A release run of nextest without
    package history takes the larger of its first need and the release workspace peak.
    """
    cutoff = store.utc_iso((now - timedelta(days=HISTORY_DAYS)).timestamp())
    before = store.utc_iso(now.timestamp())
    measured: list[int] = []
    exact: list[int] = []
    compile_peaks: list[int] = []
    compile_index: list[int] = []
    repository_peaks: dict[str, list[int]] = {}
    repository_index: dict[str, list[int]] = {}
    histories = compiling_history(history, include_build_arguments=True)
    for sample_step, joined in histories.items():
        samples = [(item, evidence) for item, evidence in joined if sample_step not in TEST_STEPS
                   or in_test_history(history_cargo_profile(item, evidence.arguments), item.get("status"), tests)]
        selected = repository_history([entry[0] for entry in samples], repository)
        selected_ids = {id(item) for item in selected}
        for item, evidence in samples:
            if id(item) not in selected_ids:
                continue
            peak = cast(int, item["anon_peak_bytes"])
            selection = (history_selection(item, evidence) if sample_step in TEST_STEPS
                         else compile_history_selection(item.get("package"), evidence.arguments))
            sample_package = selection.package
            workspace_requested = "--workspace" in evidence.arguments
            if not sample_package or workspace_requested:
                repository_peaks.setdefault(sample_step, []).append(peak)
            if (sample_step in ("check", "build")
                    and (step != "nextest" or not workspace_requested)
                    and sample_package == package):
                compile_peaks.append(peak)
            if (sample_step != step or selection.scope != "filtered"
                    or sample_package != package
                    or (width is not None and item.get("test_threads") != width)):
                continue
            measured.append(peak)
            if filters and selection.filters == filters:
                exact.append(peak)
    if measured:
        package_peak = percentile(measured, share_percent=share_percent)
        if exact and (exact_peak := percentile(exact, share_percent=share_percent)) >= package_peak:
            return ExpectedPeak(exact_peak, "measured", len(exact))
        return ExpectedPeak(package_peak, "measured", len(measured))
    indexed: list[int] = []
    indexed_exact: list[int] = []
    if repository.legacy_name or step == "nextest":
        try:
            with step_index(file_marks.read_path_in(root)) as (connection, columns):
                argv_column = "argv" if "argv" in columns else "NULL"
                status_column = "status" if "status" in columns else "NULL"
                compile_clause = " AND crates_compiled > 0" if "crates_compiled" in columns else ""
                repository_clause = "repo = ? AND repo != ''"
                repository_parameters: tuple[str, ...] = (repository.legacy_name,)
                if step == "nextest" and "repo_identity" in columns:
                    repository_clause = (f"(repo_identity = ? OR ({repository_clause} "
                                         + "AND (repo_identity IS NULL OR repo_identity IN ('', ?))))")
                    repository_parameters = (repository.key, repository.legacy_name, store.UNKNOWN_IDENTITY)
                rows = cast(list[tuple[int, str | None, str, int | None]], connection.execute(
                    f"SELECT peak_mem_bytes, {argv_column}, step, {status_column} FROM steps "
                    + f"WHERE host = ? AND {repository_clause} AND step IN (?, 'check', 'build') "
                    + "AND started_at >= ? AND started_at < ? AND peak_mem_bytes > 0" + compile_clause,
                    (host, *repository_parameters, step, cutoff, before),
                ).fetchall())
                for value, raw_argv, sample_step, status in rows:
                    arguments = history_arguments(raw_argv)
                    if sample_step in TEST_STEPS and not in_test_history(
                            test_cargo_profile(arguments), status, tests):
                        continue
                    selection = test_selection(arguments)
                    sample_package = selection.package
                    workspace_requested = "--workspace" in arguments
                    if not sample_package or workspace_requested:
                        repository_index.setdefault(sample_step, []).append(value)
                    if sample_step in ("check", "build"):
                        if ((step != "nextest" or not workspace_requested)
                                and sample_package == package):
                            compile_index.append(int(value))
                    elif (sample_package == package and selection.scope == "filtered"
                          and (width is None or test_threads(arguments) == width)):
                        indexed.append(int(value))
                        if filters and selection.filters == filters:
                            indexed_exact.append(int(value))
        except (OSError, sqlite3.Error):
            pass
    for values in (indexed_exact, indexed):
        if values:
            return ExpectedPeak(int(percentile(values, share_percent=share_percent) * ANON_SHARE), "buildlog", len(values))
    if isinstance(tests, ReleaseTestHistory):
        # The first need already includes the compile history of the package and the workspace.
        compile_peaks, compile_index = [], []
        repository_peaks = {name: values for name, values in repository_peaks.items() if name == step}
        repository_index = {name: values for name, values in repository_index.items() if name == step}
    if compile_peaks:
        return ExpectedPeak(percentile(compile_peaks, share_percent=share_percent), "measured", len(compile_peaks))
    if compile_index:
        return ExpectedPeak(int(percentile(compile_index, share_percent=share_percent) * ANON_SHARE),
                            "buildlog", len(compile_index))
    floor = (tests.first_need if isinstance(tests, ReleaseTestHistory)
             else ExpectedPeak(FILTERED_FLOOR, "fallback", 0))
    if step != "nextest":
        return floor
    peaks = [ExpectedPeak(percentile(values, share_percent=share_percent), "measured", len(values))
             for values in repository_peaks.values()]
    peaks.extend(ExpectedPeak(int(percentile(values, share_percent=share_percent) * ANON_SHARE),
                              "buildlog", len(values))
                 for sample_step, values in repository_index.items() if sample_step not in repository_peaks)
    peaks.append(floor)
    return max(peaks, key=lambda peak: peak.bytes)


def current_worktree_steps(root: Path, host: str, worktree: str,
                          now: datetime) -> list[dict[str, object]]:
    """Use a validated indexed prefix plus every newly appended recorder line.

    The index is only an acceleration: missing, replaced or incompatible data
    makes us read the canonical file instead. Partial or corrupt tails refuse
    freshness rather than hiding a more recent build.
    This reader holds one lock for os.fstat and file_marks.marks and rejects partial tails that whole_rows skips.
    """
    prefixes: dict[str, tuple[int, str]] = {}
    indexed: dict[str, list[dict[str, object]]] = {}
    try:
        with closing(sqlite3.connect(file_marks.read_only_uri(root), uri=True)) as connection:
            _ = connection.execute("BEGIN")
            prefixes = {path: (offset, marks) for path, offset, marks in cast(
                list[tuple[str, int, str]], connection.execute("SELECT path, offset, marks FROM files").fetchall())}
            columns = ("src", "started_at", "ended_at", "step", "argv", "test_build_key",
                       "status", "tests_run", "sweep_freed_bytes")
            cutoff = store.utc_iso((now - timedelta(days=1)).timestamp())
            result = connection.execute(
                "SELECT " + ", ".join(columns) + " FROM steps WHERE host = ? AND worktree = ? "
                + "AND (ended_at >= ? OR started_at >= ?)", (host, worktree, cutoff, cutoff))
            for values in cast(list[tuple[object, ...]], result.fetchall()):
                row: dict[str, object] = dict(zip(columns, values))
                indexed.setdefault(str(row["src"]), []).append(row)
    except sqlite3.Error:
        prefixes = {}
    rows: list[dict[str, object]] = []
    months = {now.strftime("%Y-%m"), (now - timedelta(days=1)).strftime("%Y-%m")}
    for month in sorted(months):
        path = root / host / f"{month}.jsonl"
        try:
            handle = path.open("rb")
        except FileNotFoundError:
            continue
        with handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            source = path.relative_to(root).as_posix()
            offset, marks = prefixes.get(source, (0, ""))
            if (offset <= os.fstat(handle.fileno()).st_size
                    and marks == file_marks.marks(handle, offset)):
                rows.extend(indexed.get(source, []))
            else:
                offset = 0
            _ = handle.seek(offset)
            for line in handle:
                if not line.endswith(b"\n"):
                    raise ValueError("incomplete build-log tail")
                raw = cast(object, json.loads(line))
                if not isinstance(raw, dict):
                    raise ValueError("invalid build-log record")
                row = cast(dict[str, object], raw)
                if (row.get("kind") == "step" and row.get("host") == host
                        and row.get("worktree") == worktree):
                    rows.append(row)
    return rows


def is_fresh_test(root: Path, host: str, worktree: str, package: str,
                  scope: TestScope, tree_key: str, now: datetime,
                  output_roots: CargoOutputRoots | CargoOutputUnavailable) -> bool:
    """Only the last completed matching test build can prove the targets fresh.

    The key covers Cargo build inputs, not nextest's run-only selection. Read
    the recorder's current JSONL, since the derived index can lag a finished step.
    """
    if (not tree_key or not package or not worktree
            or isinstance(output_roots, CargoOutputUnavailable)):
        return False
    before = store.utc_iso(now.timestamp())
    try:
        rows = current_worktree_steps(root, host, worktree, now)
        rows.sort(key=lambda row: (str(row.get("ended_at") or ""),
                                   str(row.get("started_at") or "")), reverse=True)
        for row in rows:
            ended = str(row.get("ended_at") or "")
            if row.get("step") != "nextest" or not ended or ended >= before:
                continue
            arguments = history_arguments(row.get("argv"))
            if test_package(arguments) != package or test_scope(arguments) != scope:
                continue
            tests_run = row.get("tests_run")
            if row.get("test_build_key") != tree_key or not (
                    row.get("status") == 0 or isinstance(tests_run, int) and tests_run > 0):
                return False
            finished = epoch(ended)
            # Sweep deletion records are retained for one day. Older builds
            # cannot prove that their target survived an intervening sweep.
            if now.timestamp() - finished >= 24 * 60 * 60:
                return False
            targets = {output_roots.target_directory, output_roots.build_directory}
            if any(not target.is_dir() for target in targets):
                return False
            from scripts.lint import tmp_sweep

            state = tmp_sweep.state_dir()
            try:
                deleted = cast(object, json.loads((state / tmp_sweep.TARGET_DELETES_NAME).read_text()))
            except FileNotFoundError:
                deleted = {}
            if not isinstance(deleted, dict):
                return False
            for path, timestamp in cast(dict[str, object], deleted).items():
                if Path(path).resolve() in targets:
                    if (not isinstance(timestamp, (float, int)) or not math.isfinite(timestamp)
                            or timestamp >= finished):
                        return False
            for sweep in rows:
                started = str(sweep.get("started_at") or "")
                freed = sweep.get("sweep_freed_bytes")
                if (sweep.get("step") == "sweep" and ended <= started < before
                        and (not isinstance(freed, (int, float)) or freed > 0)):
                    return False
            return True
    except (OSError, ValueError, TypeError, sqlite3.Error):
        pass
    return False


@dataclass(frozen=True)
class NoFreshHistory:
    """No completed zero-compile measurement supplies a fresh promise."""


def fresh_test_peak(repository: RepositoryIdentity, step: str, host: str, now: datetime,
                    root: Path, width: int | None, scope: TestScope,
                    filters: tuple[str, ...], package: str,
                    history: EstimateHistory, *,
                    tests: TestHistory = NORMAL_TEST_HISTORY,
                    share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE) -> ExpectedPeak | NoFreshHistory:
    """Use only completed zero-compile measurements of this package and scope."""
    cutoff = store.utc_iso((now - timedelta(days=HISTORY_DAYS)).timestamp())
    before = store.utc_iso(now.timestamp())
    try:
        with closing(sqlite3.connect(file_marks.read_only_uri(root), uri=True)) as connection:
            rows = cast(list[tuple[str | None, str, int | None, str, int | None]], connection.execute(
                "SELECT call_id, argv, peak_mem_bytes, repo, status FROM steps WHERE host = ? "
                + "AND step = ? AND started_at >= ? AND started_at < ? AND ended_at < ? "
                + "AND crates_compiled = 0 AND (status = 0 OR tests_run > 0)",
                (host, step, cutoff, before, before),
            ).fetchall())
    except (OSError, sqlite3.Error):
        return NoFreshHistory()
    calls: dict[str, list[tuple[str, bool]]] = {}
    indexed: list[int] = []
    indexed_exact: list[int] = []
    for call_id, raw_argv, peak, sample_repo, status in rows:
        arguments = history_arguments(raw_argv)
        if (test_package(arguments) != package or test_scope(arguments) != scope
                or (width is not None and test_threads(arguments) != width)):
            continue
        exact = bool(filters) and test_filters(arguments) == filters
        profile = test_cargo_profile(arguments)
        if call_id:
            calls.setdefault(call_id, []).append((profile, exact))
        if (in_test_history(profile, status, tests)
                and repository.legacy_name and sample_repo == repository.legacy_name
                and isinstance(peak, int) and peak > 0):
            indexed.append(peak)
            if exact:
                indexed_exact.append(peak)
    measured: list[int] = []
    measured_exact: list[int] = []
    for item in history.rows.get(step, []):
        call_id = item.get("call_id")
        if not isinstance(call_id, str):
            continue
        matches = [exact for profile, exact in calls.get(call_id, [])
                   if in_test_history(profile, item.get("status"), tests)]
        if (not matches or not history_matches_repository(item, repository)
                or ("cargo_profile" in item
                    and not in_test_history(history_cargo_profile(item, ()), item.get("status"), tests))
                or item.get("test_scope", scope) != scope
                or item.get("package", package) != package
                or (width is not None and item.get("test_threads") != width)):
            continue
        peak = cast(int, item["anon_peak_bytes"])
        measured.append(peak)
        if matches[-1]:
            measured_exact.append(peak)
    for values, source in ((measured_exact, "measured"), (indexed_exact, "buildlog"),
                           (measured, "measured"), (indexed, "buildlog")):
        if values:
            peak = percentile(values, share_percent=share_percent)
            if source == "buildlog":
                peak = int(peak * ANON_SHARE)
            return ExpectedPeak(max(FILTERED_FLOOR, peak),
                                cast(Literal["measured", "buildlog"], source), len(values))
    return NoFreshHistory()

GENERIC_REPO_NAMES = frozenset({"", "repo", "c", "clone", "scratch", "tmp", "repository"})
_GIT_IDENTITIES: dict[tuple[str, str], tuple[Repository, str]] = {}


def clear_git_identity_cache() -> None:
    """Clear identities after a test changes an origin or replaces a repository."""
    _GIT_IDENTITIES.clear()


def git_identity(argv: list[str], cwd: str) -> tuple[Repository, str]:
    if not argv:
        return UnknownRepository(), ""
    directory = os.path.abspath(record.git_directory(argv, cwd))
    key = (directory, cwd)
    if key not in _GIT_IDENTITIES:
        _GIT_IDENTITIES[key] = _read_git_identity(directory, cwd)
    return _GIT_IDENTITIES[key]


def _read_git_identity(directory: str, cwd: str) -> tuple[Repository, str]:
    facts = record.git_facts(directory)
    worktree = Path(facts["worktree"] or cwd).name
    key = repository.repository_key(directory)
    if key == store.UNKNOWN_IDENTITY:
        return UnknownRepository(), worktree
    if key.startswith(repository.MANIFEST_IDENTITY_PREFIX):
        manifest = Path(key.removeprefix(repository.MANIFEST_IDENTITY_PREFIX))
        return RepositoryIdentity(key, manifest.parent.name), Path(directory).resolve().name
    checkout_name = Path(facts["repo_path"] or cwd).name
    if key.startswith("git-root:"):
        return RepositoryIdentity(key, checkout_name), worktree
    name = key.rsplit("/", 1)[-1]
    legacy = name if checkout_name == name and name not in GENERIC_REPO_NAMES else ""
    return RepositoryIdentity(key, name, legacy), worktree


@dataclass(frozen=True)
class ReusableEstimate:
    pass


@dataclass(frozen=True)
class StepEstimate:
    profile: StepProfile | ProgramProfile
    cache: FreshTest | ReusableEstimate


def no_build_history_generation() -> NoBuildHistoryGeneration:
    return NoBuildHistoryGeneration()


@dataclass(frozen=True)
class RepositoryLocation:
    repository: Repository
    worktree: str


@dataclass(frozen=True)
class ReadRepositoryAtUse:
    pass


READ_REPOSITORY_AT_USE = ReadRepositoryAtUse()


def step_estimate(argv: list[str], cwd: str, profile: InferFromArgv | StepProfile | ProgramProfile,
                  now: datetime | Callable[[], datetime], root: Path, policy: AdmissionPolicy, *,
                  first_peak_bytes: int,
                  share_percent: int | progress.ConfiguredPeakShare = progress.CONFIGURED_PEAK_SHARE,
                  build_history_generation: Callable[[], BuildHistoryGeneration | NoBuildHistoryGeneration] = no_build_history_generation,
                  location: RepositoryLocation | ReadRepositoryAtUse = READ_REPOSITORY_AT_USE
                  ) -> StepEstimate:
    """Resolve one estimate before admission connects."""
    estimate_time = now() if callable(now) else now
    fresh = False
    package, filters = test_package(argv), test_filters(argv)
    if isinstance(profile, ProgramProfile):
        sizing = profile.sizing
        if not sizing.estimated_at or estimate_time.timestamp() - sizing.estimated_at >= policy.timing.estimate_refresh_seconds:
            peak = program_peak_estimate(profile.program, store.host_name(), estimate_time, root,
                                         sizing.first_peak_bytes, share_percent=share_percent,
                                         folder=program_history_folder(profile))
            type_bytes = gate_type_reservation_bytes(argv) if profile.program == "gate" else 0
            profile = replace(profile, sizing=replace(sizing,
                estimate=FirstProgramPeak(type_bytes) if type_bytes > peak.bytes else peak,
                estimated_at=estimate_time.timestamp()))
    elif isinstance(profile, StepProfile) and profile.estimated_at and estimate_time.timestamp() - profile.estimated_at >= policy.timing.estimate_refresh_seconds:
        profile = InferFromArgv()
    if isinstance(profile, InferFromArgv):
        repository, worktree = (git_identity(argv, cwd) if isinstance(location, ReadRepositoryAtUse)
                                else (location.repository, location.worktree))
        repo = repository.name if isinstance(repository, RepositoryIdentity) else ""
        scope = test_scope(argv)
        step = parse.step_name(argv) if argv else "build"
        host = store.host_name()
        worktree_path = ""
        if step == "nextest" and package and os.environ.get("BUILDLOG_TEST_BUILD_KEY"):
            directory = record.git_directory(argv, cwd)
            worktree_path = record.git_facts(directory)["worktree"] or ""
        target_dir = os.environ.get("BUILDLOG_TEST_TARGET_DIR", "")
        build_dir = os.environ.get("BUILDLOG_TEST_BUILD_DIR", "")
        output_roots = (CargoOutputRoots(Path(worktree_path).resolve(), Path(target_dir).resolve(),
                                        Path(build_dir).resolve())
                        if Path(target_dir).is_absolute() and Path(build_dir).is_absolute()
                        else CargoOutputUnavailable("verify did not save both output roots"))
        fresh = (step == "nextest" and is_fresh_test(
            root, host, worktree_path, package, scope,
            os.environ.get("BUILDLOG_TEST_BUILD_KEY", ""), estimate_time, output_roots))
        generation = build_history_generation() if step == "build" else NoBuildHistoryGeneration()
        if step == "build" and callable(now):
            estimate_time = now()
        peak = expected_peak(repository, step, host, estimate_time, root, scope=scope,
                             package=package, filters=filters, targets=check_targets(argv), fresh=fresh,
                             shape=build_shape(argv) if step == "build" else NO_BUILD_SHAPE,
                             cargo_profile=test_cargo_profile(argv),
                             first_peak_bytes=first_peak_bytes, share_percent=share_percent)
        profile = StepProfile(repo, step, worktree, peak, repository, scope, estimate_time.timestamp(),
                              generation)
    elif isinstance(profile, StepProfile) and not profile.estimated_at:
        profile = replace(profile, estimated_at=estimate_time.timestamp())
    return StepEstimate(profile, FreshTest() if fresh else ReusableEstimate())


def epoch(instant: str) -> float:
    try:
        return datetime.fromisoformat(instant.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0
