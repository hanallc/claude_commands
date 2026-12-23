#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Show repository test times and gate module times for the current host."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import gzip
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import subprocess
import sys
import zlib
from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from scripts.buildlog import index as index, parse, repository, store, treekey
    from scripts.buildlog.mac_outcome import DURATION_NOT_RECORDED, DurationNotRecorded
else:
    from scripts.buildlog import index
    from scripts.buildlog import parse
    from scripts.buildlog import repository
    from scripts.buildlog import store
    from scripts.buildlog import treekey
    from scripts.buildlog.mac_outcome import DURATION_NOT_RECORDED, DurationNotRecorded

TOOL_REPOSITORY = Path(__file__).resolve().parents[2]
from scripts.lib import conf, file_lock, git_files
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.terminal_cells import print_table, seconds
from scripts.lib.user_zone import user_zone
from scripts.production.gate_modules import discover_test_modules
from scripts.test_times.gate_record import TYPE_CHECK_ALONE_SQL, TYPE_CHECK_JOB

# Each AWS gate host name starts with this prefix; `top --host aws` selects every such host.
AWS_HOST_PREFIX = "ip-"
AWS_HOST_PATTERN = f"{AWS_HOST_PREFIX}%"
AWS_HOSTS = "aws"


def query(connection: sqlite3.Connection, sql: str,
          parameters: Sequence[object] = ()) -> list[dict[str, object]]:
    return list(query_rows(connection, sql, parameters))


def query_rows(connection: sqlite3.Connection, sql: str,
               parameters: Sequence[object] = ()) -> Iterator[dict[str, object]]:
    """Name the columns at the SQLite boundary."""
    cursor = connection.execute(sql, parameters)
    columns = cast(list[tuple[str, ...]], cursor.description)
    names = [column[0] for column in columns]
    try:
        for row in cast(Iterator[tuple[object, ...]], cursor):
            yield dict(zip(names, row, strict=True))
    finally:
        cursor.close()


@dataclass(frozen=True)
class ThresholdNotRecorded:
    """The legacy run does not record its test threshold."""


@dataclass(frozen=True)
class ModuleAttempt:
    run_id: str
    started_at: str
    suite: str
    module: str
    attempt: int
    restart: str
    times_missing: str
    wall_s: float
    cpu_s: float
    peak_mib: float
    status: int
    tests_run: int
    tests_s: float
    aborted: bool
    slow_test_s: float | ThresholdNotRecorded

    @classmethod
    def from_row(cls, row: dict[str, object]) -> ModuleAttempt:
        threshold = row["slow_test_s"]
        return cls(str(row["run_id"]), str(row["started_at"]), str(row["suite"]), str(row["module"]),
                   int(str(row["attempt"])), str(row["restart"]), str(row["times_missing"]),
                   float(str(row["wall_s"])), float(str(row["cpu_s"])), float(str(row["peak_mib"])),
                   int(str(row["status"])), int(str(row["tests_run"])), float(str(row["tests_s"])),
                   bool(row["aborted"]),
                   ThresholdNotRecorded() if threshold is None else float(str(threshold)))

    @property
    def key(self) -> tuple[str, str]:
        return self.suite, self.module

    @property
    def name(self) -> str:
        return f"{self.suite}/{self.module}"


MODULE_ATTEMPTS_QUERY = """
    SELECT m.*, r.aborted, r.slow_test_s FROM gate_modules m JOIN gate_runs r ON r.id = m.run_id
"""


@dataclass(frozen=True)
class KeptTest:
    test: str
    duration_s: float


def kept_tests(connection: sqlite3.Connection, attempt: ModuleAttempt) -> list[KeptTest]:
    return [KeptTest(str(row["test"]), float(str(row["duration_s"])))
            for row in query(connection, """
                SELECT test, duration_s FROM gate_tests
                WHERE run_id = ? AND suite = ? AND module = ? AND attempt = ?
                ORDER BY duration_s DESC, test
            """, (attempt.run_id, attempt.suite, attempt.module, attempt.attempt))]


def local_time(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(user_zone()).strftime("%m-%d %H:%M")


def verdict(status: int) -> str:
    return "PASS" if status == 0 else "RED"


def run_mark(aborted: bool) -> str:
    return "aborted" if aborted else ""


def mebibytes(value: float) -> str:
    return f"{value:.3f}"


def ranking_git(repo: Path, *arguments: str, input_text: str | None = None,
                missing_ok: bool = False) -> str:
    """Read Git history without fetching missing objects."""
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *arguments],
        input=input_text, capture_output=True, text=True, check=False, timeout=treekey.GIT_TIMEOUT_S,
        env={**os.environ, **treekey.NO_FETCH_ENVIRONMENT},
    )
    if result.returncode == 1 and missing_ok:
        return ""
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"git {arguments[0]} failed")
    return result.stdout


def resolve_run_commits(repo: Path, revisions: set[str]) -> dict[str, str]:
    """Resolve recorded commit IDs in one Git batch."""
    names = sorted(revision for revision in revisions if re.fullmatch(r"[0-9a-fA-F]{4,64}", revision))
    if not names:
        return {}
    replies = ranking_git(repo, "cat-file", "--batch-check", input_text="\n".join(names) + "\n")
    resolved: dict[str, str] = {}
    for name, reply in zip(names, replies.splitlines(), strict=True):
        commit, kind, *_ = reply.split()
        if kind == "commit":
            resolved[name] = commit
    return resolved


def merge_base_times(repo: Path, main: str, commits: set[str]) -> dict[str, int | None]:
    """Find the merge-base times for unmeasured commits with one graph walk."""
    tips = sorted(commits)
    graph = ranking_git(repo, "rev-list", "--topo-order", "--timestamp", "--parents", "--stdin",
                        input_text="\n".join([main, *tips]) + "\n")
    main_ancestors = {main}
    pending = {tip: 1 << number for number, tip in enumerate(tips)}
    covered: dict[str, int] = {}
    ages: dict[str, int | None] = dict.fromkeys(tips)
    ambiguous: set[str] = set()
    for line in graph.splitlines():
        stamp, commit, *parents = line.split()
        bits = pending.pop(commit, 0)
        blocked = covered.pop(commit, 0)
        if commit in main_ancestors:
            main_ancestors.update(parents)
            # Each bit names a run. An earlier base masks its ancestors for that run.
            while bits:
                bit = bits & -bits
                tip = tips[bit.bit_length() - 1]
                if ages[tip] is not None:
                    ambiguous.add(tip)
                ages[tip] = int(stamp)
                bits ^= bit
                blocked |= bit
        for parent in parents:
            if blocked:
                covered[parent] = covered.get(parent, 0) | blocked
            if bits or blocked:
                pending[parent] = (pending.get(parent, 0) | bits) & ~covered.get(parent, 0)

    # Git chooses the base when a run has several equally good common ancestors.
    for tip in ambiguous:
        base = ranking_git(repo, "merge-base", tip, main).strip()
        ages[tip] = int(ranking_git(repo, "show", "-s", "--format=%ct", base).strip())
    return ages


def top_cache_root() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "claude" / "test-times"


def run_code_ages(repo: Path, revisions: set[str]) -> dict[str, int | None]:
    """Cache known merge-base times for the main commit and shallow boundary."""
    if not revisions:
        return {}
    main = ranking_git(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main^{commit}",
                       missing_ok=True).strip()
    if not main:
        return {}
    resolved = resolve_run_commits(repo, revisions)
    shallow_file = git_files.locate(repo).common_dir / "shallow"
    try:
        shallow = sha256(shallow_file.read_bytes()).hexdigest()
    except FileNotFoundError:
        shallow = ""
    path = top_cache_root() / "gate-top-code-age.json"
    ages: dict[str, int] = {}
    try:
        payload = cast(object, json.loads(path.read_text()))
        if isinstance(payload, dict):
            document = cast(dict[str, object], payload)
            saved = document.get("times")
            if document.get("main") == main and document.get("shallow") == shallow and isinstance(saved, dict):
                ages = {commit: age for commit, age in cast(dict[str, object], saved).items()
                        if type(age) is int}
    except (OSError, ValueError):
        pass
    missing = set(resolved.values()) - ages.keys()
    found = merge_base_times(repo, main, missing) if missing else {}
    known = {commit: age for commit, age in found.items() if age is not None}
    if known:
        ages.update(known)
        try:
            write_text_atomic(path, json.dumps({"main": main, "shallow": shallow, "times": ages}) + "\n")
        except OSError:
            pass
    return {name: ages.get(commit) for name, commit in resolved.items()}


TOP_ATTEMPTS_QUERY = """
    SELECT m.run_id, m.started_at, m.suite, m.module, m.attempt, m.restart, m.times_missing,
           m.wall_s, m.cpu_s, m.peak_mib, m.status, m.tests_run, m.tests_s, r.aborted,
           r.slow_test_s
    FROM gate_modules m JOIN gate_runs r ON r.id = m.run_id
"""


def top_histories(connection: sqlite3.Connection, repo: Path, modules: set[tuple[str, str]], count: int,
                  host_test: str, host_value: str, checkouts: list[str], oldest: str
                  ) -> tuple[dict[tuple[str, str], list[ModuleAttempt]], dict[str, int | None]]:
    """Read the newest code first and return module histories with the run code times."""
    placeholders = ", ".join("?" for _ in checkouts)
    runs = query(connection, f"""
        SELECT id, sha, started_at FROM gate_runs
        WHERE host {host_test} ? AND checkout IN ({placeholders}) AND aborted = 0 AND started_at >= ?
    """, (host_value, *checkouts, oldest))
    if not runs:
        return {}, {}
    ages = run_code_ages(repo, {str(row["sha"]) for row in runs})
    code_times = {str(row["id"]): ages.get(str(row["sha"])) for row in runs}

    def order(row: dict[str, object]) -> tuple[bool, int, str, str]:
        age = code_times[str(row["id"])]
        return age is not None, age or 0, str(row["started_at"]), str(row["id"])

    run_ids = [str(row["id"]) for row in sorted(runs, key=order, reverse=True)]
    positions = {run_id: position for position, run_id in enumerate(run_ids)}
    histories: dict[tuple[str, str], list[ModuleAttempt]] = defaultdict(list)
    # A full run usually fills one slot for nearly every module.
    for run_id in run_ids[:count]:
        seen: set[tuple[str, str]] = set()
        for row in query_rows(connection, TOP_ATTEMPTS_QUERY + f"""
            WHERE m.run_id = ? AND m.host {host_test} ? AND m.started_at >= ?
              AND m.restart = '' AND m.status = 0
            ORDER BY m.suite, m.module, m.attempt
        """, (run_id, host_value, oldest)):
            key = str(row["suite"]), str(row["module"])
            if key in modules and key not in seen:
                seen.add(key)
                histories[key].append(ModuleAttempt.from_row(row))

    if len(run_ids) > count:
        starts = [str(row["started_at"]) for row in runs]
        time_bounds = min(starts), max(starts)
        for folder, filename in modules:
            key = folder, filename
            history = histories.get(key, [])
            if len(history) == count:
                continue
            candidates: dict[int, dict[str, object]] = {}
            for row in query_rows(connection, TOP_ATTEMPTS_QUERY + f"""
                WHERE m.suite = ? AND m.module = ? AND m.host {host_test} ?
                  AND m.started_at BETWEEN ? AND ? AND m.restart = '' AND m.status = 0
                ORDER BY m.attempt
            """, (folder, filename, host_value, *time_bounds)):
                position = positions.get(str(row["run_id"]))
                if position is not None and position >= count and position not in candidates:
                    candidates[position] = row
            for position in sorted(candidates)[:count - len(history)]:
                histories[key].append(ModuleAttempt.from_row(candidates[position]))
    return histories, code_times


def showrunner_checkout(name: str) -> Path:
    """Find the checkout of the showrunner that a staff ID or a name selects."""
    # Load staff and production documents only for a non-AWS module ranking.
    from scripts.production import session_staff, staff
    from scripts.production.development_roles import base_kind
    from scripts.production.production_doc import Refusal

    try:
        record = staff.snapshot()
    except staff.StaffAbsent as error:
        raise ValueError(f"no staff record for showrunner {name!r}") from error
    row = record.by_id(staff.StaffId(name))
    if row is None or row not in staff.active(record, row.kind) or base_kind(row.kind) != "showrunner":
        found = session_staff.MemberSources(()).member(session_staff.ShowrunnerMember(name), record)
        if isinstance(found, session_staff.NoSuchMember):
            raise ValueError(f"showrunner {name!r} is missing from the staff record")
        row = found.row
    document = row.doc
    if isinstance(document, staff.DocUnfilled):
        raise ValueError(f"showrunner {name!r} has no production document in the staff record")
    try:
        return session_staff.showrunner_folder(document.path, machine=document.machine)
    except Refusal as error:
        raise ValueError(str(error)) from error


def top(connection: sqlite3.Connection, host: str, limit: int, repo: Path) -> None:
    scripts = repo / "scripts"
    modules = {(suite, path.relative_to(scripts).as_posix().split("/", 1)[1])
               for suite, path in discover_test_modules(repo)}
    config = conf.read("test_times")
    count = config.whole("slowest.claude_commands.runs")
    if host == AWS_HOSTS:
        host_test, host_value = "LIKE", AWS_HOST_PATTERN
        checkout = Path(config.text("slowest.claude_commands.aws_checkout")).expanduser().resolve()
        checkouts = [str(row["checkout"]) for row in query(connection,
                     "SELECT DISTINCT checkout FROM gate_runs WHERE host LIKE ?", (host_value,))
                     if Path(str(row["checkout"])).expanduser().resolve() == checkout]
    else:
        host_test, host_value = "=", host
        checkouts = [str(showrunner_checkout(config.text("slowest.claude_commands.showrunner")))]
    checkout_parameters = ", ".join(["?"] * len(checkouts))
    oldest = cutoff(config.whole("slowest.nextest.max_age_days"))
    histories, code_times = top_histories(connection, repo, modules, count, host_test, host_value, checkouts, oldest)
    type_rows = query(connection, TOP_ATTEMPTS_QUERY + f"""
        WHERE m.suite = ? AND m.module = ? AND m.host {host_test} ? AND m.restart = ''
          AND m.status = 0 AND m.started_at >= ? AND r.aborted = 0
          AND r.checkout IN ({checkout_parameters})
        ORDER BY m.started_at DESC, m.run_id DESC, m.attempt
        LIMIT 1
    """, (*TYPE_CHECK_JOB, host_value, oldest, *checkouts))
    unmeasured = [f"{folder}/{filename}" for folder, filename in sorted(modules - histories.keys())]
    ranked = sorted(((statistics.median(attempt.cpu_s for attempt in history), history)
                     for history in histories.values()), key=lambda item: (-item[0], item[1][0].name))[:limit]
    output: list[list[str]] = []
    zone = user_zone()
    for rank, (median, history) in enumerate(ranked, 1):
        last = max(history, key=lambda attempt: (attempt.started_at, attempt.run_id))
        tests_run = str(last.tests_run)
        slowest = ""
        if last.times_missing:
            tests_run = slowest = "times missing"
        else:
            tests = kept_tests(connection, last)
            if tests:
                slowest = f"{tests[0].test} {seconds(tests[0].duration_s)} s"
        code_time = code_times[last.run_id]
        code_date = "unknown" if code_time is None else datetime.fromtimestamp(code_time, zone).strftime("%m-%d")
        output.append([str(rank), last.name, seconds(median),
                       seconds(statistics.median(attempt.wall_s for attempt in history)), seconds(last.wall_s),
                       tests_run, slowest, str(len(history)), code_date])
    print_table(["rank", "suite/module", "median CPU s", "median s", "last s", "tests run",
                 "slowest kept test", "runs counted", "code date"], output, "no modules recorded yet")
    if output:
        print(f"{len(output)} modules; sum of median CPU {seconds(sum(item[0] for item in ranked))} s")
    if type_rows:
        last_type = ModuleAttempt.from_row(type_rows[0])
        print(f"{last_type.name} runs nightly, so it is not ranked: "
              + f"last run {seconds(last_type.cpu_s)} CPU s, {seconds(last_type.wall_s)} s")
    if unmeasured:
        print(f"unmeasured: {len(unmeasured)} live modules: {', '.join(unmeasured)}")


def cutoff(days: int) -> str:
    return store.utc_iso((datetime.now(UTC) - timedelta(days=days)).timestamp())


@dataclass
class NextestHistory:
    binary: str
    test: str
    passed_seconds: list[float] = field(default_factory=list)
    runs_kept: int = 0
    failures: int = 0
    last_seconds: float | DurationNotRecorded = DURATION_NOT_RECORDED

    @property
    def median_seconds(self) -> float | DurationNotRecorded:
        return statistics.median(self.passed_seconds) if self.passed_seconds else DURATION_NOT_RECORDED

    @property
    def rank(self) -> tuple[bool, float, str, str]:
        duration = self.median_seconds if self.passed_seconds else self.last_seconds
        value = duration if isinstance(duration, float) else 0.0
        return not self.passed_seconds, -value, self.binary, self.test


def nextest_top(connection: sqlite3.Connection, host: str, limit: int, repo: Path, identity: str) -> None:
    """Rank retained nextest results within one repository, host and age limit."""
    config = conf.read("test_times")
    threshold = parse.nextest_slow_test_s()
    histories: dict[tuple[str, str], NextestHistory] = {}
    for row in query_rows(connection, """
        SELECT t.binary, t.test, t.status, t.duration_s FROM steps s INDEXED BY steps_host_started
        JOIN tests t ON t.step_id = s.id
        WHERE s.repo_identity = ? AND s.host = ? AND s.started_at >= ?
        ORDER BY s.started_at
    """, (identity, host, cutoff(config.whole("slowest.nextest.max_age_days")))):
        binary, name = str(row["binary"]), str(row["test"])
        key = binary, name
        if key not in histories:
            histories[key] = NextestHistory(binary, name)
        history = histories[key]
        history.runs_kept += 1
        status = str(row["status"])
        recorded_duration = row["duration_s"]
        duration = recorded_duration if isinstance(recorded_duration, float) else DURATION_NOT_RECORDED
        if status in ("passed", "flaky") and isinstance(duration, float):
            history.passed_seconds.append(duration)
        if status in ("failed", "timed_out"):
            history.failures += 1
        history.last_seconds = duration
    ranked = sorted(histories.values(), key=lambda history: history.rank)[:limit]
    print(f"repository: {repo.name} ({identity}); host: {host}; recorded threshold: > {seconds(threshold)} s")
    print_table(["rank", "binary", "test", "median s", "runs kept", "failed / timed out", "last s"], [
        [str(rank), history.binary, history.test,
         seconds(median) if isinstance(median := history.median_seconds, float) else "",
         str(history.runs_kept), str(history.failures),
         seconds(history.last_seconds) if isinstance(history.last_seconds, float) else ""]
        for rank, history in enumerate(ranked, 1)], "no nextest tests recorded yet")


def suites(connection: sqlite3.Connection, host: str, days: int) -> None:
    rows = query(connection, """
        SELECT r.*, (
            SELECT m.suite || '/' || m.module FROM gate_modules m
            WHERE m.run_id = r.id ORDER BY m.wall_s DESC, m.suite, m.module LIMIT 1
        ) AS slowest FROM gate_runs r
        WHERE r.host = ? AND r.started_at >= ? ORDER BY r.started_at DESC, r.id DESC
    """, (host, cutoff(days)))
    print_table(["start", "host", "selection", "modules run", "tests run", "wall s", "status", "slowest module", "run"], [
        [local_time(str(row["started_at"])), str(row["host"]), str(row["selection"]),
         str(row["modules_run"]), "" if row["tests_run"] is None else str(row["tests_run"]),
         seconds(float(str(row["wall_s"]))), verdict(int(str(row["status"]))),
         str(row["slowest"] or ""), run_mark(bool(row["aborted"]))] for row in rows])


def suite(connection: sqlite3.Connection, host: str, folder: str, days: int) -> None:
    rows = query(connection, """
        SELECT s.*, r.aborted FROM gate_suites s JOIN gate_runs r ON r.id = s.run_id
        WHERE s.host = ? AND s.suite = ? AND s.started_at >= ?
        ORDER BY s.started_at DESC, s.run_id DESC
    """, (host, folder, cutoff(days)))
    print_table(["start", "suite", "wall s", "status", "run"], [
        [local_time(str(row["started_at"])), str(row["suite"]), seconds(float(str(row["wall_s"]))),
         verdict(int(str(row["status"]))), run_mark(bool(row["aborted"]))] for row in rows],
        f"no gate runs recorded for suite {folder}")


def module(connection: sqlite3.Connection, host: str, name: str, runs: int) -> None:
    folder, filename = name.split("/", 1)
    attempts = [ModuleAttempt.from_row(row) for row in query(connection, MODULE_ATTEMPTS_QUERY + """
        WHERE m.host = ? AND m.suite = ? AND m.module = ?
        ORDER BY m.started_at DESC, m.run_id DESC, m.attempt DESC LIMIT ?
    """, (host, folder, filename, runs))]
    output: list[list[str]] = []
    for attempt in attempts:
        if attempt.key == TYPE_CHECK_JOB:
            tests_run = tests_s = overhead = slowest = ""
        elif attempt.times_missing:
            tests_run = "times missing"
            tests_s = overhead = slowest = f"times missing: {attempt.times_missing}"
        else:
            tests_run = str(attempt.tests_run)
            tests_s = seconds(attempt.tests_s)
            overhead = seconds(attempt.wall_s - attempt.tests_s)
            slowest = "; ".join(f"{test.test} {seconds(test.duration_s)} s"
                                for test in kept_tests(connection, attempt)[:3])
        output.append([local_time(attempt.started_at), str(attempt.attempt) + (" hold" if attempt.restart else ""),
                       seconds(attempt.wall_s), seconds(attempt.cpu_s), mebibytes(attempt.peak_mib),
                       verdict(attempt.status), tests_run, tests_s, overhead, slowest,
                       run_mark(attempt.aborted)])
    print_table(["start", "attempt", "wall s", "CPU s", "peak MiB", "status", "tests run", "tests s",
                 "import and fixture s", "slowest kept tests", "run"], output,
                f"no gate runs recorded for module {name}")


def test(connection: sqlite3.Connection, host: str, text: str, runs: int) -> None:
    # instr treats the search text as a literal substring.
    identities: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    for row in query(connection, """
        SELECT suite, module, test, min(started_at) AS first_at FROM gate_tests
        WHERE host = ? AND instr(test, ?) > 0 GROUP BY suite, module, test
    """, (host, text)):
        identities[str(row["suite"]), str(row["module"])][str(row["test"])] = str(row["first_at"])
    candidates: list[ModuleAttempt] = []
    for (folder, filename), names in identities.items():
        seen: set[str] = set()
        for row in query_rows(connection, MODULE_ATTEMPTS_QUERY + """
            WHERE m.suite = ? AND m.module = ? AND m.host = ? AND m.started_at >= ?
            ORDER BY m.started_at DESC, m.run_id DESC, m.attempt DESC
        """, (folder, filename, host, min(names.values()))):
            attempt = ModuleAttempt.from_row(row)
            if attempt.run_id not in seen and len(seen) == runs:
                break
            seen.add(attempt.run_id)
            candidates.append(attempt)
    newest = sorted({(attempt.started_at, attempt.run_id) for attempt in candidates}, reverse=True)[:runs]
    selected = {item[1] for item in newest}
    output: list[list[str]] = []
    for attempt in sorted(candidates, key=lambda item: (
            item.started_at, item.run_id, item.attempt), reverse=True):
        if attempt.run_id not in selected:
            continue
        kept = {str(row["test"]): row for row in query(connection, """
            SELECT test, duration_s, status FROM gate_tests
            WHERE run_id = ? AND suite = ? AND module = ? AND attempt = ?
        """, (attempt.run_id, attempt.suite, attempt.module, attempt.attempt))}
        for name, first_at in sorted(identities[attempt.key].items()):
            if attempt.started_at < first_at:
                continue
            duration = ""
            if attempt.times_missing:
                status = "times missing"
            elif name in kept:
                row = kept[name]
                duration, status = seconds(float(str(row["duration_s"]))), str(row["status"])
            elif isinstance(attempt.slow_test_s, ThresholdNotRecorded):
                status = "not kept (slow_test_s unknown)"
            else:
                status = f"not kept (faster than {seconds(attempt.slow_test_s)} s or did not run)"
            output.append([local_time(attempt.started_at), attempt.name, name, duration, status,
                           run_mark(attempt.aborted)])
    print_table(["start", "suite/module", "test", "duration s", "status", "run"],
                output, f"no tests recorded matching {text}")


def main_line(repo: Path) -> tuple[str, frozenset[str]]:
    """Name the origin/main tip and the commits on its first-parent line.

    A run is a run of main only when main pointed at its exact commit. A candidate tip that a merge took later
    is an ancestor of main but is not on this line.
    """
    tip = ranking_git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}").strip()
    return tip, frozenset(ranking_git(repo, "rev-list", "--first-parent", tip).split())


def run_place(host: str) -> str:
    return "aws" if host.startswith(AWS_HOST_PREFIX) or "compute.internal" in host else host


def reds(connection: sqlite3.Connection, repo: Path, text: str, days: int) -> None:
    """Split red results of matching tests into runs of main and runs of candidate tips."""
    since = cutoff(days)
    tip, main = main_line(repo)
    print(f"main line: first parents of origin/main {tip[:10]}", file=sys.stderr)
    rows = query(connection, """
        SELECT t.started_at, t.run_id, r.host, r.sha, t.suite, t.module, t.test, t.status
        FROM gate_tests t JOIN gate_runs r ON r.id = t.run_id
        WHERE instr(t.test, ?) > 0 AND t.status IN ('fail', 'error') AND t.started_at >= ?
        ORDER BY t.started_at, t.run_id, t.module, t.test
    """, (text, since))
    keys = sorted({(str(row["suite"]), str(row["module"])) for row in rows})
    module_runs = {key: {(str(run["run_id"]), str(run["sha"])) for run in query(connection, """
        SELECT m.run_id, r.sha FROM gate_modules m JOIN gate_runs r ON r.id = m.run_id
        WHERE m.suite = ? AND m.module = ? AND m.started_at >= ?
    """, (*key, since))} for key in keys}
    commits = resolve_run_commits(repo, {str(row["sha"]) for row in rows}
                                  | {sha for runs in module_runs.values() for _, sha in runs})

    def on_main(sha: object) -> bool:
        return commits.get(str(sha), "") in main

    output = [[local_time(str(row["started_at"])), run_place(str(row["host"])), str(row["run_id"]),
               str(row["sha"])[:10], "main" if on_main(row["sha"]) else "candidate",
               f"{row['suite']}/{row['module']}", str(row["test"]), str(row["status"])] for row in rows]
    print_table(["start", "place", "run", "sha", "role", "suite/module", "test", "status"],
                output, f"no red results in {days} days for tests matching {text}")
    for suite, module in keys:
        red = [row for row in rows if (row["suite"], row["module"]) == (suite, module)]
        main_red = {str(row["run_id"]) for row in red if on_main(row["sha"])}
        candidate_red = {str(row["run_id"]) for row in red} - main_red
        main_runs = sum(on_main(sha) for _, sha in module_runs[(suite, module)])
        print(f"{suite}/{module}: red in {len(main_red)} of {main_runs} main runs; "
              + f"red in {len(candidate_red)} candidate runs.")


TREND_CACHE_VERSION = 5
TREND_LABELS = {"full": "full suite runs", "types": "type check alone runs", "affected": "targeted tests"}
TREND_CACHE_NAME = "gate-trend.json"
TREND_HEADERS = ["day", "runs", "CPU mean", "CPU p95", "wall mean", "wall p95",
                 "cost mean", "cost p95", "cost total"]


@dataclass(frozen=True)
class CostNotRecorded:
    """The run has no confirmed lifetime and rate in the cost ledger."""

    absent: bool = False


@dataclass(frozen=True)
class TrendRun:
    cpu_s: float
    wall_s: float
    modules: int
    run_id: str


@dataclass(frozen=True)
class TrendDay:
    place: str
    selection: str
    cells: tuple[str, ...]
    run_ids: tuple[str, ...]


@dataclass
class TrendCache:
    zone: str
    completed_refresh_started_at: float = 0.0
    days: dict[str, list[TrendDay]] = field(default_factory=dict)


def read_trend_cache() -> TrendCache:
    zone = str(user_zone())
    try:
        document = cast(dict[str, object], json.loads((store.root() / TREND_CACHE_NAME).read_text()))
        if document["version"] != TREND_CACHE_VERSION or document["zone"] != zone:
            return TrendCache(zone)
        days = cast(dict[str, list[dict[str, object]]], document["days"])
        return TrendCache(zone, float(str(document["completed_refresh_started_at"])), {
            day: [TrendDay(str(row["place"]), str(row["selection"]),
                           tuple(cast(list[str], row["cells"])), tuple(cast(list[str], row["run_ids"]))) for row in rows]
            for day, rows in days.items()})
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return TrendCache(zone)


def write_trend_cache(cache: TrendCache) -> None:
    write_text_atomic(store.root() / TREND_CACHE_NAME, json.dumps({
        "version": TREND_CACHE_VERSION, "zone": cache.zone,
        "completed_refresh_started_at": cache.completed_refresh_started_at,
        "days": {day: [{"place": row.place, "selection": row.selection, "cells": row.cells, "run_ids": row.run_ids}
                       for row in rows] for day, rows in cache.days.items()},
    }, sort_keys=True) + "\n")


def refresh_trend_index() -> None:
    """Certify the start only after the index update completes."""
    started = datetime.now(UTC).timestamp()
    if not index.reader_updates(store.root()):
        return
    _ = index.update()
    with file_lock.exclusive(store.root() / (TREND_CACHE_NAME + ".lock")):
        if (store.root() / TREND_CACHE_NAME).exists():
            cache = read_trend_cache()
            cache.completed_refresh_started_at = max(cache.completed_refresh_started_at, started)
            write_trend_cache(cache)


def gate_costs() -> dict[str, Decimal | CostNotRecorded]:
    """Join reservations to runs and price confirmed lifetimes with applied rates."""
    # Load the AWS cost code only for the trend report.
    from scripts.aws_target import ledger
    from scripts.build_targets import target_config

    try:
        evidence = ledger.CostLedger(target_config.ssh_target_state_directory("aws")).read_snapshot()
    except ledger.LedgerUnavailable:
        return {}
    return {"gate-" + row.attempt:
            row.rate.usd_per_hour * Decimal(row.state.at - row.at) / Decimal(3600) + ledger.gate_allowance(row).usd
            if isinstance(row.state, ledger.GateTerminated) and row.rate.source != "not priced" else
            CostNotRecorded(absent=isinstance(row.state, ledger.GateAbsent))
            for row in evidence.gate_reservations}


def gate_run_cost(connection: sqlite3.Connection, run_id: str,
                  costs: dict[str, Decimal | CostNotRecorded]) -> Decimal | CostNotRecorded:
    cost = costs.get(run_id)
    if isinstance(cost, Decimal) or (cost is not None and not cost.absent):
        return cost
    if not costs or Path(run_id).name != run_id:
        return CostNotRecorded()

    # The first booking of a split gate starts no box. The result uses the UTC start month.
    from scripts.aws_target import ledger

    row = next(query_rows(connection, "SELECT started_at FROM gate_runs WHERE id = ?", (run_id,)), None)
    if row is None:
        return CostNotRecorded()
    month = store.month(datetime.fromisoformat(str(row["started_at"])).timestamp())
    path = store.root() / store.CLOUD_GATE_PLACE / store.RESULTS_DIR / month / f"{run_id}.json.gz"
    try:
        with gzip.open(path, "rb") as source:
            boxes = ledger.rows(ledger.mapping(cast(object, json.load(source))), "boxes")
        attempts = [ledger.text(box, "attempt") for box in boxes]
    except (OSError, EOFError, ValueError, zlib.error, ledger.LedgerUnavailable):
        return CostNotRecorded()
    if len(attempts) < 2 or len(set(attempts)) != len(attempts):
        return CostNotRecorded()
    total = Decimal(0)
    for attempt in attempts:
        part = costs.get("gate-" + attempt)
        if not isinstance(part, Decimal):
            return CostNotRecorded()
        total += part
    return total


def nearest_rank(values: Sequence[float] | Sequence[Decimal]) -> float | Decimal:
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def trend_day(connection: sqlite3.Connection, day: date,
              costs: dict[str, Decimal | CostNotRecorded]) -> list[TrendDay]:
    """Sum all module attempts before grouping the passing runs."""
    zone = user_zone()
    start = datetime.combine(day, datetime.min.time(), zone)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone)
    groups: dict[tuple[str, str], list[TrendRun]] = defaultdict(list)
    for row in query_rows(connection, f"""
        SELECT r.id, r.host, r.wall_s, r.modules_run,
               CASE WHEN r.selection = 'full' AND {TYPE_CHECK_ALONE_SQL}
                    THEN 'types' ELSE r.selection END AS selection,
               (SELECT sum(m.cpu_s) FROM gate_modules m WHERE m.run_id = r.id) AS cpu_s
        FROM gate_runs r
        WHERE r.started_at >= ? AND r.started_at < ? AND r.status = 0
          AND coalesce(r.aborted, 0) = 0
          AND (r.selection = 'full' OR (r.selection = 'affected' AND r.modules_run > 0))
    """, (start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S"),
          end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S"))):
        if row["cpu_s"] is None:
            continue
        host = str(row["host"])
        place = "aws" if str(row["id"]) in costs or host.startswith(AWS_HOST_PREFIX) or "compute.internal" in host else host
        groups[place, str(row["selection"])].append(TrendRun(
            float(str(row["cpu_s"])), float(str(row["wall_s"])), int(str(row["modules_run"])), str(row["id"])))
    output: list[TrendDay] = []
    for (place, selection), runs in sorted(groups.items()):
        cpu = [run.cpu_s for run in runs]
        wall = [run.wall_s for run in runs]
        cells = [day.isoformat(), str(len(runs)), f"{statistics.mean(cpu):.0f}", f"{nearest_rank(cpu):.0f}",
                 f"{statistics.mean(wall):.0f}", f"{nearest_rank(wall):.0f}"]
        if selection == "affected":
            cells.append(f"{statistics.median(run.modules for run in runs):g}")
        output.append(TrendDay(place, selection, tuple(cells), tuple(run.run_id for run in runs)))
    return output


def trend(connection: sqlite3.Connection, days: int) -> None:
    """Read finished days from the cache and compute the other days."""
    today = datetime.now(user_zone()).date()
    settle = conf.read("test_times").number("trend_settle_minutes") * 60
    costs = gate_costs()
    rows: list[TrendDay] = []
    with file_lock.exclusive(store.root() / (TREND_CACHE_NAME + ".lock")):
        cache = read_trend_cache()
        for offset in range(days - 1, -1, -1):
            day = today - timedelta(days=offset)
            key = day.isoformat()
            if key in cache.days:
                rows.extend(cache.days[key])
                continue
            daily = trend_day(connection, day, costs)
            rows.extend(daily)
            end = datetime.combine(day + timedelta(days=1), datetime.min.time(), user_zone()).timestamp()
            if cache.completed_refresh_started_at >= end + settle:
                cache.days[key] = daily
        write_trend_cache(cache)
    groups: dict[tuple[str, str], list[TrendDay]] = defaultdict(list)
    for row in rows:
        groups[row.place, row.selection].append(row)
    if not groups:
        print("no gate runs recorded yet")
    for (place, selection), daily_rows in sorted(
            groups.items(), key=lambda item: (item[0][0], item[0][1] != "full")):
        label = TREND_LABELS[selection]
        print(f"{place} {label}")
        headers = TREND_HEADERS + (["median modules run"] if selection == "affected" else [])
        rendered: list[tuple[str, ...]] = []
        uncosted = 0
        for row in daily_rows:
            charged = [cost for run_id in row.run_ids
                       if place == "aws" and isinstance(cost := gate_run_cost(connection, run_id, costs), Decimal)]
            costs_text = ("—", "—", "—")
            if charged:
                total = sum(charged, Decimal(0))
                costs_text = (f"${total / len(charged):.3f}", f"${nearest_rank(charged):.3f}", f"${total:.3f}")
            if place == "aws":
                uncosted += len(row.run_ids) - len(charged)
            rendered.append((*row.cells[:6], *costs_text, *row.cells[6:]))
        print_table(headers, rendered)
        if uncosted:
            print(f"{uncosted} of {sum(int(row.cells[1]) for row in daily_rows)} runs have no cost record.")


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("use a positive whole number")
    return number


ReportCommand = Literal["top", "suites", "suite", "module", "test", "reds", "trend"]


@dataclass(init=False)
class ReportRequestArguments(argparse.Namespace):
    command: ReportCommand
    limit: int
    repo: Path
    host: str
    days: int
    runs: int
    subject: str


def arguments(argv: list[str]) -> ReportRequestArguments:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    top_parser = subcommands.add_parser("top", help="rank gate modules by median CPU or nextest tests by median time")
    _ = top_parser.add_argument("--limit", type=positive, default=20)
    _ = top_parser.add_argument("--repo", type=Path, default=Path.cwd())
    _ = top_parser.add_argument("--host", default=store.host_name())
    trend_parser = subcommands.add_parser("trend",
        help="show daily CPU, wall time and cost for full suites, type checks alone and targeted tests")
    _ = trend_parser.add_argument("--days", type=positive, default=conf.read("test_times").whole("trend_days"))
    suites_parser = subcommands.add_parser("suites", help="show gate runs")
    _ = suites_parser.add_argument("--days", type=positive, default=7)
    suite_parser = subcommands.add_parser("suite", help="show one folder suite")
    _ = suite_parser.add_argument("subject", metavar="folder")
    _ = suite_parser.add_argument("--days", type=positive, default=7)
    module_parser = subcommands.add_parser("module", help="show each execution of one module")
    _ = module_parser.add_argument("subject", metavar="folder/file")
    _ = module_parser.add_argument("--runs", type=positive, default=20)
    test_parser = subcommands.add_parser("test", help="find kept test names by substring")
    _ = test_parser.add_argument("subject", metavar="text")
    _ = test_parser.add_argument("--runs", type=positive, default=20)
    reds_parser = subcommands.add_parser(
        "reds", help="split red results of matching tests into runs of main and runs of candidate tips")
    _ = reds_parser.add_argument("subject", metavar="text")
    _ = reds_parser.add_argument("--days", type=positive, default=7)
    _ = reds_parser.add_argument("--repo", type=Path, default=TOOL_REPOSITORY)
    if not argv or argv[0].startswith("--") and argv[0] != "--help":
        argv = ["top", *argv]
    request = parser.parse_args(argv, namespace=ReportRequestArguments())
    if request.command == "module" and ("/" not in request.subject or not all(request.subject.split("/", 1))):
        parser.error("module needs <folder>/<file>")
    return request


def open_report_index() -> sqlite3.Connection:
    """Read a complete index with these gate tables."""
    root = store.root()
    path = index.complete_gate_index_in(root)
    if isinstance(path, index.NoCompleteGateIndex):
        if not index.reader_updates(root):
            raise index.IndexNotReady
        _ = index.update()
        path = index.index_path()
    connection = sqlite3.connect(index.read_only_path_uri(path), uri=True,
                                 timeout=index.BUSY_TIMEOUT_MS / 1000)
    _ = connection.execute("PRAGMA query_only = ON")
    try:
        connection.execute(f"SELECT 1 FROM {', '.join(index.GATE_TABLES)} LIMIT 0").close()
    except BaseException:
        connection.close()
        raise
    return connection


def rows_as_of(connection: sqlite3.Connection) -> None:
    """Show the time of the last row change in the user's zone."""
    completed = cast(tuple[str] | None, connection.execute(
        "SELECT value FROM meta WHERE key = 'updated_at'"
    ).fetchone())
    if completed is not None:
        zone = user_zone()
        moment = datetime.fromtimestamp(float(completed[0]), zone)
        stamp = moment.strftime("%H:%M %Z" if moment.date() == datetime.now(zone).date() else "%m-%d %H:%M %Z")
        print(f"rows as of {stamp}", file=sys.stderr)


def refresh_after_report() -> None:
    """Refresh in a detached child after the report releases its output."""
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    if os.fork():
        return
    status = 1
    try:
        _ = os.setsid()
        descriptor = os.open(os.devnull, os.O_RDWR)
        for target in (0, 1, 2):
            _ = os.dup2(descriptor, target)
        if descriptor > 2:
            os.close(descriptor)
        refresh_trend_index()
        status = 0
    finally:
        os._exit(status)


def main(argv: list[str] | None = None) -> int:
    request = arguments(sys.argv[1:] if argv is None else argv)
    if request.command == "trend" and index.reader_updates(store.root()):
        store.root().mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(store.root() / (TREND_CACHE_NAME + ".lock")):
            cache = read_trend_cache()
            if not cache.completed_refresh_started_at:
                started = datetime.now(UTC).timestamp()
                _ = index.update()
                cache.completed_refresh_started_at = started
                write_trend_cache(cache)
    try:
        connection = open_report_index()
    except index.IndexNotReady as error:
        print(f"test times unavailable: {error}", file=sys.stderr)
        return 1
    except sqlite3.OperationalError as error:
        if not str(error).startswith("no such table: gate_"):
            raise
        print(f"test times unavailable: {error}; run `buildlog reindex`", file=sys.stderr)
        return 1
    with closing(connection):
        connection.execute("BEGIN").close()
        host = store.host_name()
        match request.command:
            case "top":
                repo = request.repo.expanduser().resolve()
                repo = Path(treekey.worktree(str(repo)) or str(repo))
                identity = repository.repository_key(str(repo))
                if identity == store.UNKNOWN_IDENTITY:
                    print(f"repository identity unavailable for {repo}", file=sys.stderr)
                    return 1
                if identity == repository.repository_key(str(TOOL_REPOSITORY)):
                    try:
                        top(connection, request.host, request.limit, repo)
                    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                        print(f"module ranks unavailable: {error}", file=sys.stderr)
                        return 1
                else:
                    nextest_top(connection, request.host, request.limit, repo, identity)
            case "trend":
                trend(connection, request.days)
            case "suites":
                suites(connection, host, request.days)
            case "suite":
                suite(connection, host, request.subject, request.days)
            case "module":
                module(connection, host, request.subject, request.runs)
            case "test":
                test(connection, host, request.subject, request.runs)
            case "reds":
                try:
                    reds(connection, request.repo.expanduser().resolve(), request.subject, request.days)
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    print(f"red results unavailable: {error}", file=sys.stderr)
                    return 1
        rows_as_of(connection)
    refresh_after_report()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
