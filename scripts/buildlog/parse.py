"""Facts read from a step's argv and output.

The output is what invoke.sh's run() tee'd: stdout and stderr interleaved and
without a terminal, so cargo drew no progress bar and no color. ANSI is
stripped all the same, and a line keeps only the text after its last carriage
return, for tools that redraw a line in place.

Every count here is of what the log shows. A step that failed before cargo
printed its "Finished" line has no build time, so finished_s is None rather
than 0: None means "not measured", never "zero".
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import BinaryIO, NotRequired, TypedDict

from scripts.lib import conf

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")

# "1m 05s" or "0.39s"; cargo switches to minutes past 60 seconds.
DURATION = r"(?:(\d+)m\s*)?(\d+(?:\.\d+)?)s"
CARGO_FINISHED = re.compile(r"^\s*Finished\b.*\btarget\(s\) in " + DURATION + r"\s*$")
# mend: "Finished in 0.25s (check: 0.25s, mend: 0.00s)". The check part is
# its cargo build, the counterpart of cargo's own Finished line.
MEND_FINISHED = re.compile(r"^\s*Finished in " + DURATION + r" \(check: " + DURATION + r", mend: " + DURATION + r"\)")
CRATE = re.compile(r"^\s*(?:Compiling|Checking|Documenting) (?P<crate>\S+) v\d")
DIAGNOSTIC = re.compile(r"^(warning|error)(?:\[[\w:-]+\])?: ")
NOT_DIAGNOSTIC = re.compile(
    r"generated \d+ warnings?|build failed|could not compile|aborting due to|test run failed"
)
LOCATION = re.compile(r"^\s*--> (\S.*)$")

# "  TRY 2 PASS [   0.003s] (3/5) alpha tests::flaky": an optional retry
# number, the status, the duration ("[>  60.000s]" on SLOW), an optional
# progress counter ("(───)" on a retried attempt) and binary then test.
TEST_LINE = re.compile(
    r"^\s*(?:TRY (\d+) )?([A-Z][A-Z0-9-]*) \[\s*>?\s*(\d+(?:\.\d+)?)s\]\s+"
    + r"(?:\((\s*\d+/\d+|[─-]+)\)\s+)?(\S+)\s+(\S.*?)\s*$"
)
SUMMARY = re.compile(r"^\s*Summary \[\s*[\d.]+s\]\s+(\d+)(?:/\d+)? tests? run:(.*)$")
STRESS_SUMMARY = re.compile(
    r"^\s*Summary \[\s*[\d.]+s\] \d+(?:/\d+)? stress run iterations?: "
    + r"(\d+) passed(?:, (\d+) failed)?(; cancelled due to .*)?\s*$",
    re.MULTILINE,
)
NOT_RESULT = frozenset({"START", "DELAY", "RETRY", "CANCEL", "SKIP", "FLAKY", "SETUP"})
PASSED = frozenset({"PASS", "LEAK", "TMPASS"})
TIMED_OUT = frozenset({"TIMEOUT", "TMT"})

MEND_APPLIED = re.compile(r"^\s*mend: applied\b(.*)$")
MEND_NONE = re.compile(r"^\s*mend: no\b.*\bfix(?:es)? available")
# "would remove" is --dry-run's wording and frees nothing, so only "removed".
SWEEP_ORPHANS = re.compile(r"\bremoved \d+ orphaned files \((\d+(?:\.\d+)?) (GiB|MiB)\)")
SWEEP_UNITS = re.compile(r"\bremoved \d+ build units and \d+ incremental dirs \((\d+(?:\.\d+)?) (GiB|MiB)\)")
SWEEP_DOC = re.compile(r"\bremoved \S.* \((\d+(?:\.\d+)?) (GiB|MiB)\), rebuilt by the next doc run")
UNIT_BYTES = {"GiB": 1 << 30, "MiB": 1 << 20}


def stress_failed(text: str) -> bool:
    """Check every nextest stress summary, including earlier runs in a script."""
    if "Summary" not in text and "\x1b" not in text:
        return False
    return any(match[1] == "0" or int(match[2] or 0) > 0 or match[3] is not None
               for match in STRESS_SUMMARY.finditer(ANSI.sub("", text)))


class TestRow(TypedDict):
    binary: str
    test: str
    status: str
    attempts: int
    duration_s: float | None
    slow: bool


class ObservedNextestTests(TypedDict):
    by_binary: dict[str, list[str]]
    complete: bool


class LogFacts(TypedDict):
    finished_s: float | None
    crates_compiled: int | None
    compiled_crate_names: list[str] | None
    warnings: int | None
    errors: int | None
    tests_run: int | None
    tests_passed: int | None
    tests_failed: int | None
    tests_skipped: int | None
    tests_flaky: int | None
    tests_retried: int | None
    tests: list[TestRow] | None
    observed_tests: NotRequired[ObservedNextestTests]
    mend_fixes: int | None
    mend_check_s: float | None
    mend_s: float | None
    sweep_freed_bytes: int | None


def no_facts() -> LogFacts:
    """What a step without a captured log records: nothing measured."""
    return {
        "finished_s": None,
        "crates_compiled": None,
        "compiled_crate_names": None,
        "warnings": None,
        "errors": None,
        "tests_run": None,
        "tests_passed": None,
        "tests_failed": None,
        "tests_skipped": None,
        "tests_flaky": None,
        "tests_retried": None,
        "tests": None,
        "mend_fixes": None,
        "mend_check_s": None,
        "mend_s": None,
        "sweep_freed_bytes": None,
    }


def command_context(argv: list[str], cwd: str, environment: Mapping[str, str]) -> tuple[list[str], str, dict[str, str]]:
    """Apply env options and assignments before identifying the command."""
    words, effective = list(argv), dict(environment)
    if not words or PurePath(words[0]).name != "env":
        return words, cwd, effective
    position, options = 1, True
    while position < len(words):
        word = words[position]
        if options and word == "--":
            options = False
        elif options and word in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
            if position + 1 >= len(words):
                return [], cwd, effective
            value = words[position + 1]
            if word in ("-u", "--unset"):
                _ = effective.pop(value, None)
            elif word in ("-C", "--chdir"):
                cwd = str((Path(cwd) / value).resolve())
            else:
                words[position:position + 2] = shlex.split(value)
                continue
            position += 1
        elif options and word.startswith("--unset="):
            _ = effective.pop(word.partition("=")[2], None)
        elif options and word.startswith("--chdir="):
            cwd = str((Path(cwd) / word.partition("=")[2]).resolve())
        elif options and word in ("-i", "--ignore-environment", "-"):
            effective.clear()
        elif options and word in ("-v", "--debug"):
            pass
        elif "=" in word and not word.startswith("-"):
            name, _, value = word.partition("=")
            effective[name] = value
            options = False
        else:
            break
        position += 1
    return words[position:], cwd, effective


def command_words(argv: list[str]) -> list[str]:
    """Return the command after its env options and assignments."""
    return command_context(argv, os.getcwd(), {})[0]


CARGO_BUILD_VERBS = frozenset({
    "build", "b", "check", "c", "clippy", "test", "t", "nextest", "run", "r", "bench", "doc", "d",
    "rustc", "rustdoc", "fix", "install", "miri", "mend",
})
CARGO_VALUE_OPTIONS = frozenset({
    "-C", "--config", "-Z", "--color", "--manifest-path", "--lockfile-path", "--target-dir", "--target",
    "-j", "--jobs", "-p", "--package", "--exclude", "-F", "--features", "--profile", "--message-format",
    "--artifact-dir", "--out-dir",
})


def cargo_subcommand_index(arguments: Sequence[str]) -> int | None:
    """Find cargo's subcommand with the cargo wrapper's toolchain, option and value rules."""
    skip_value = False
    for index, argument in enumerate(arguments):
        if skip_value:
            skip_value = False
        elif argument in CARGO_VALUE_OPTIONS:
            skip_value = True
        elif not argument.startswith(("+", "-")):
            return index
    return None


CI_CARGO_FRONT = "ci_cargo_front.py"


@dataclass(frozen=True)
class CargoFrontCall:
    """The CI cargo front's own options, each "" when absent, and the words it gives cargo."""
    front: str
    shared_folder: str
    cargo: str
    arguments: tuple[str, ...]


def cargo_front_call(arguments: Sequence[str]) -> CargoFrontCall:
    """Split the words after ci_cargo_front.py into its options and cargo's words."""
    values = {"--front": "", "--shared-folder": "", "--cargo": ""}
    rest = tuple(arguments)
    for option in values:
        if rest[:1] == (option,) and len(rest) > 1:
            values[option], rest = rest[1], rest[2:]
    if rest[:1] == ("--",):
        rest = rest[1:]
    return CargoFrontCall(values["--front"], values["--shared-folder"], values["--cargo"], rest)


def cargo_subcommand(arguments: Sequence[str]) -> str:
    """Return cargo's subcommand from the words after `cargo`, or "" when it has none."""
    index = cargo_subcommand_index(arguments)
    return "" if index is None else arguments[index]


def step_name(argv: list[str]) -> str:
    """clippy, mend, doc, fmt, nextest, check or sweep; the program otherwise."""
    if any(PurePath(word).name == "sweep.py" for word in argv):
        return "sweep"
    words = command_words(argv)
    if not words:
        return "unknown"
    program = PurePath(words[0]).name
    if program != "cargo":
        return program
    return cargo_subcommand(words[1:]) or "cargo"


NEXTEST_PASS_LEVELS = frozenset({"pass", "skip", "all"})


def nextest_status_is_trusted(argv: Sequence[str], environment: Mapping[str, str]) -> bool:
    """Require nextest to capture test output and report passing tests."""
    words, _, effective = command_context(list(argv), os.getcwd(), environment)
    status_level = effective.get("NEXTEST_STATUS_LEVEL", "pass")
    progress = effective.get("NEXTEST_SHOW_PROGRESS", "")
    if effective.get("NEXTEST_NO_CAPTURE", "").lower() in ("1", "true"):
        return False
    options = iter(words)
    for word in options:
        if word == "--":
            return not any(arg in ("--nocapture", "--no-capture") for arg in options) and (
                status_level in NEXTEST_PASS_LEVELS and progress != "only")
        name, equals, value = word.partition("=")
        if name in ("--no-capture", "--nocapture"):
            return False
        if name == "--status-level":
            status_level = value if equals else next(options, "")
        elif name == "--show-progress":
            progress = value if equals else next(options, "")
    return status_level in NEXTEST_PASS_LEVELS and progress != "only"


def toolchain(argv: list[str]) -> str | None:
    """The `+toolchain` a cargo argv names, as rustc takes it."""
    words = command_words(argv)
    if len(words) > 1 and PurePath(words[0]).name == "cargo" and words[1].startswith("+"):
        return words[1]
    return None


def manifest_path(argv: list[str]) -> str | None:
    for index, word in enumerate(argv):
        if word == "--manifest-path" and index + 1 < len(argv):
            return argv[index + 1]
        if word.startswith("--manifest-path="):
            return word.split("=", 1)[1]
    return None


def last_displayed_line(line: str) -> str:
    """Keep the text after the last carriage return."""
    return line.rstrip("\r").rsplit("\r", 1)[-1]


def clean_line(line: str) -> str:
    """Remove terminal controls and keep the last displayed text."""
    return last_displayed_line(ANSI.sub("", line))


def clean_lines(text: str) -> list[str]:
    return [last_displayed_line(line) for line in ANSI.sub("", text).split("\n")]


def bounded_displayed_lines(log: BinaryIO, limit: int) -> Iterator[str]:
    """Read at most limit bytes at a time and keep one prefix per redraw."""
    prefix = b""
    last_frame = ""
    while block := log.readline(limit):
        complete = block.endswith(b"\n")
        block = block.removesuffix(b"\n")
        if complete and not prefix and not last_frame:
            yield clean_line(block.decode("utf-8", errors="replace"))
            continue
        frames = block.split(b"\r")
        unfinished = frames.pop()
        for frame in frames:
            prefix += frame[:limit - len(prefix)]
            if prefix:
                last_frame = clean_line(prefix.decode("utf-8", errors="replace")) or last_frame
            prefix = b""
        prefix += unfinished[:limit - len(prefix)]
        if complete:
            yield clean_line(prefix.decode("utf-8", errors="replace")) or last_frame
            prefix = b""
            last_frame = ""
    if prefix or last_frame:
        yield clean_line(prefix.decode("utf-8", errors="replace")) or last_frame


def seconds(minutes: str | None, secs: str) -> float:
    return int(minutes or 0) * 60 + float(secs)


def build_seconds(lines: list[str]) -> tuple[float | None, float | None, float | None]:
    """Build time, then mend's check and own time; mend's check stands in for cargo's."""
    cargo: list[float] = []
    checks: list[float] = []
    mends: list[float] = []
    for line in lines:
        match = CARGO_FINISHED.match(line)
        if match:
            cargo.append(seconds(match.group(1), match.group(2)))
            continue
        match = MEND_FINISHED.match(line)
        if match:
            checks.append(seconds(match.group(3), match.group(4)))
            mends.append(seconds(match.group(5), match.group(6)))
    mend_check = round(sum(checks), 3) if checks else None
    mend = round(sum(mends), 3) if mends else None
    if checks:
        return mend_check, mend_check, mend
    return (round(sum(cargo), 3) if cargo else None), mend_check, mend


def diagnostics(lines: list[str], *, strip_gate_indent: bool = False) -> tuple[int, int]:
    """Distinct warnings and errors: a diagnostic cargo repeats for each target counts once."""
    seen: set[tuple[str, str, str]] = set()
    for index, line in enumerate(lines):
        if strip_gate_indent:
            line = line.removeprefix("  ")
        match = DIAGNOSTIC.match(line)
        if not match or NOT_DIAGNOSTIC.search(line):
            continue
        location = ""
        if index + 1 < len(lines):
            found = LOCATION.match(lines[index + 1])
            if found:
                location = found.group(1)
        seen.add((match.group(1), line, location))
    warnings = sum(1 for kind, _, _ in seen if kind == "warning")
    return warnings, len(seen) - warnings


class Summary(TypedDict):
    run: int
    passed: int
    failed: int
    skipped: int
    flaky: int


def summary_counts(rest: str) -> Summary:
    def count(pattern: str) -> int:
        return sum(int(found.group(1)) for found in re.finditer(pattern, rest))

    return {
        "run": 0,
        "passed": count(r"(\d+) passed"),
        "failed": count(r"(\d+) failed") + count(r"(\d+) timed out") + count(r"(\d+) exec failed"),
        "skipped": count(r"(\d+) skipped"),
        "flaky": count(r"(\d+) flaky"),
    }


def result_status(word: str) -> str:
    if word in PASSED:
        return "passed"
    if word in TIMED_OUT:
        return "timed_out"
    return "failed"


def nextest_slow_test_s() -> float:
    """Read the nextest recording threshold at use."""
    return conf.read("test_times").number("nextest_slow_test_s")


@dataclass(frozen=True)
class NextestResults:
    timing_rows: list[TestRow]
    summaries: list[Summary]
    observed: ObservedNextestTests


def test_results(lines: list[str]) -> NextestResults:
    """Read result names and keep timing rows for failures, retries and slow tests.

    Captured test output can contain a summary. Use the last summary to
    exclude any results that nextest repeats after it.
    """
    summary_line = len(lines)
    summaries: list[Summary] = []
    for position in range(len(lines) - 1, -1, -1):
        if found := SUMMARY.match(lines[position]):
            counts = summary_counts(found.group(2))
            counts["run"] = int(found.group(1))
            summaries.append(counts)
            summary_line = position
            break
    tests: dict[tuple[str, str], TestRow] = {}
    unfinished: set[tuple[str, str]] = set()
    completed = 0
    for position, line in enumerate(lines):
        if position == summary_line:
            break
        match = TEST_LINE.match(line)
        if not match:
            continue
        attempt_text, word, duration, progress, binary, test = match.groups()
        if word in NOT_RESULT:
            continue
        name = (binary, test)
        row = tests.setdefault(
            name,
            {"binary": binary, "test": test, "status": "passed", "attempts": 0, "duration_s": None, "slow": False},
        )
        if word == "SLOW":
            row["slow"] = True
            unfinished.add(name)
            continue
        if progress and "/" not in progress:
            unfinished.add(name)
        else:
            unfinished.discard(name)
            completed += 1
        attempt = int(attempt_text) if attempt_text else 1
        if attempt >= row["attempts"]:
            row["attempts"] = attempt
            row["status"] = result_status(word)
            row["duration_s"] = float(duration)
    if not tests:
        return NextestResults([], summaries, {"by_binary": {}, "complete": False})
    slow_test_s = nextest_slow_test_s()
    rows: list[TestRow] = []
    names: dict[str, list[str]] = {}
    for row in tests.values():
        names.setdefault(row["binary"], []).append(row["test"])
        if row["attempts"] == 0:
            row["attempts"] = 1
        if row["status"] == "passed" and row["attempts"] > 1:
            row["status"] = "flaky"
        if row["status"] != "passed" or row["attempts"] > 1 or row["slow"] or (row["duration_s"] or 0) > slow_test_s:
            rows.append(row)
    complete = bool(summaries and not unfinished and completed == len(tests) == summaries[0]["run"])
    return NextestResults(rows, summaries, {"by_binary": names, "complete": complete})


def mend_fixes(lines: list[str]) -> int | None:
    total = 0
    seen = False
    for line in lines:
        applied = MEND_APPLIED.match(line)
        if applied:
            seen = True
            total += sum(int(number.group(0)) for number in re.finditer(r"\d+", applied.group(1)))
        elif MEND_NONE.match(line):
            seen = True
    return total if seen else None


def sweep_freed(lines: list[str]) -> int:
    freed = 0
    for line in lines:
        for pattern in (SWEEP_ORPHANS, SWEEP_UNITS, SWEEP_DOC):
            match = pattern.search(line)
            if match:
                freed += int(float(match.group(1)) * UNIT_BYTES[match.group(2)])
    return freed


def log_facts(step: str, *output: str, trust_nextest_status: bool = True) -> LogFacts:
    lines = [line for stream in output for line in clean_lines(stream)]
    facts = no_facts()
    finished, mend_check, mend = build_seconds(lines)
    facts["finished_s"] = finished
    facts["mend_check_s"] = mend_check
    facts["mend_s"] = mend
    names = [match.group("crate") for line in lines if (match := CRATE.match(line))]
    facts["compiled_crate_names"] = names
    facts["crates_compiled"] = len(names)
    facts["warnings"], facts["errors"] = diagnostics(lines, strip_gate_indent=step == "gate.py")
    results = test_results(lines)
    rows, summaries = results.timing_rows, results.summaries
    if step == "nextest":
        if not trust_nextest_status:
            facts["observed_tests"] = {"by_binary": {}, "complete": False}
        elif results.observed["by_binary"]:
            facts["observed_tests"] = results.observed
    if summaries or step == "nextest":
        facts["tests"] = rows
        facts["tests_retried"] = sum(1 for row in rows if row["attempts"] > 1)
    if summaries:
        facts["tests_run"] = sum(summary["run"] for summary in summaries)
        facts["tests_passed"] = sum(summary["passed"] for summary in summaries)
        facts["tests_failed"] = sum(summary["failed"] for summary in summaries)
        facts["tests_skipped"] = sum(summary["skipped"] for summary in summaries)
        facts["tests_flaky"] = sum(summary["flaky"] for summary in summaries)
    facts["mend_fixes"] = mend_fixes(lines)
    if step == "sweep":
        facts["sweep_freed_bytes"] = sweep_freed(lines)
    return facts

def test_threads(argv: list[str]) -> int | None:
    """Return nextest's explicitly requested test width, when it is numeric."""
    for index, argument in enumerate(argv):
        value: str | None = None
        if argument in ("--test-threads", "-j"):
            if index + 1 < len(argv):
                value = argv[index + 1]
        elif argument.startswith("--test-threads="):
            value = argument.removeprefix("--test-threads=")
        elif argument.startswith("-j") and len(argument) > 2:
            value = argument[2:]
        if value is not None:
            try:
                return int(value)
            except ValueError:
                return None
    return None
