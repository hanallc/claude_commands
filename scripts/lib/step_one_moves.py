"""Run each step one test before and after its recorded source move."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from importlib import import_module
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryFile
from typing import cast
from uuid import uuid4

CHECKOUT = Path(__file__).resolve().parents[2]
INSTALLED = Path.home() / ".claude"
SCRATCH_TOOL = (str(INSTALLED / "scripts/lib/py"), str(INSTALLED / "scripts/lib/scratch.py"))
LOG_LIMIT = 12 * 1024
SINGLE_TEST = re.compile(rb"^Ran 1 test in ", re.MULTILINE)
PASS = re.compile(rb"^OK\r?$", re.MULTILINE)
FAIL = re.compile(rb"^FAILED \(failures=[1-9][0-9]*\)\r?$", re.MULTILINE)
CLEANUP = """\
from pathlib import Path
import sys
from scripts.lib import scratch
scratch.remove_marked(Path(sys.argv[1]))
"""
SINGLE_TEST_COMMAND = """\
import sys
import unittest
from scripts.lib.testing_folders import start_test_run

start_test_run()
unittest.main(module=None, argv=["unittest", "-v", sys.argv[1]])
"""


@dataclass(frozen=True)
class Replacement:
    old: str
    new: str


@dataclass(frozen=True)
class CannotMove:
    reason: str


@dataclass(frozen=True)
class MoveSpec:
    entry_point: str
    row: int
    test: str
    file: str
    change: Replacement | CannotMove
    other_tests: tuple[str, ...] = ()
    extra_edits: tuple[tuple[str, Replacement], ...] = ()


class Result(Enum):
    GREEN = "green"
    RED = "red"
    WEAK = "WEAK"
    APPLY_FAILED = "apply failed"
    TIMEOUT = "timeout"
    TEST_ERROR = "test error"
    BASELINE_FAILED = "baseline failed"


def scratch_folder() -> Path:
    """Use the scratch root outside the protected session output root."""
    environment = os.environ.copy()
    _ = environment.pop("CODEX_THREAD_ID", None)
    _ = environment.pop("CLAUDE_CODE_SESSION_ID", None)
    path = subprocess.check_output(
        [*SCRATCH_TOOL, "new", "--name", "step-one-moves"], env=environment, text=True,
    ).strip()
    return Path(path).resolve(strict=True)


def extract(tip: str, folder: Path) -> None:
    """Extract the committed tree without using Git metadata in the copy."""
    with TemporaryFile(dir=folder) as archive:
        _ = subprocess.run(
            ["git", "-C", str(CHECKOUT), "archive", tip], stdout=archive, check=True,
        )
        _ = archive.seek(0)
        _ = subprocess.run(["tar", "-x", "-C", str(folder)], stdin=archive, check=True)


def remove_scratch(folder: Path) -> None:
    _ = subprocess.run([SCRATCH_TOOL[0], "-c", CLEANUP, str(folder)], check=True)
    if folder.exists():
        raise OSError(f"The scratch folder still exists: {folder}")
    print(f"Removed scratch folder {folder}", flush=True)


def run_test(folder: Path, test: str, environment: dict[str, str]) -> Result:
    # Use the standard deadline scope name to keep the test inside MemoryMax.
    unit = f"claude-direct-test-{uuid4().hex}.scope"
    command = [
        "systemd-run", "--user", "--scope", "--collect", "-q", "-p", "MemoryMax=2G",
        "--slice-inherit", "--unit", unit, "-p", "RuntimeMaxSec=125", "-p", "KillSignal=SIGKILL",
        "--", "timeout", "120", "./scripts/lib/py", "-B", "-c", SINGLE_TEST_COMMAND, test,
    ]
    with TemporaryFile(dir=folder) as log:
        process = subprocess.run(
            command, cwd=folder, env=environment, stdout=log, stderr=subprocess.STDOUT, check=False,
        )
        size = log.tell()
        _ = log.seek(max(0, size - LOG_LIMIT))
        output = log.read(LOG_LIMIT)
    if not process.returncode and SINGLE_TEST.search(output) and PASS.search(output):
        return Result.GREEN
    print(f"{test} (exit {process.returncode})\n{output.decode(errors='replace')}", flush=True)
    if process.returncode == 124:
        return Result.TIMEOUT
    if process.returncode == 1 and b"_FailedTest" not in output and SINGLE_TEST.search(output) and FAIL.search(output):
        return Result.RED
    return Result.TEST_ERROR


def prepare_move(folder: Path, edits: Sequence[tuple[str, Replacement]],
                 originals: dict[Path, bytes]) -> dict[Path, bytes]:
    updated: dict[Path, bytes] = {}
    for name, change in edits:
        source = source_file(folder, name)
        if source not in originals:
            originals[source] = source.read_bytes()
        original = updated.get(source, originals[source])
        old = change.old.encode()
        if original.count(old) != 1:
            raise ValueError(f"{name}: the old text must occur once")
        updated[source] = original.replace(old, change.new.encode(), 1)
    for source, contents in updated.items():
        _ = compile(contents, str(source), "exec")
    return updated


def source_file(folder: Path, name: str) -> Path:
    source = folder / name
    if not source.resolve(strict=True).is_relative_to(folder):
        raise ValueError(f"The source path leaves the scratch folder: {name}")
    return source


def print_table(rows: Sequence[MoveSpec], results: dict[MoveSpec, Result]) -> None:
    print("\n| Row | Test | Result |")
    print("|---|---|---|")
    counts: Counter[Result] = Counter()
    cannot_move = 0
    for row in rows:
        if isinstance(row.change, CannotMove):
            cannot_move += 1
            outcome = "cannot move"
        else:
            result = results.get(row, Result.BASELINE_FAILED)
            counts[result] += 1
            outcome = result.value
        print(f"| {row.entry_point} {row.row} | {row.test} | {outcome} |")
    print("\nRows that cannot move")
    for row in rows:
        if isinstance(row.change, CannotMove):
            print(f"- {row.entry_point} {row.row}. {row.change.reason}")
    print(f"\nRows with a spec {len(rows)}. Swaps {len(rows) - cannot_move}. Rows that cannot move {cannot_move}.")
    for result in (Result.RED, Result.WEAK, Result.APPLY_FAILED, Result.TIMEOUT,
                   Result.TEST_ERROR, Result.BASELINE_FAILED):
        print(f"{result.value} {counts[result]}.")


def measure(folder: Path, rows: Sequence[MoveSpec]) -> int:
    output = folder / "private-test-output"
    output.mkdir()
    environment = {**os.environ, "TMPDIR": str(output)}
    _ = environment.pop("BUILDLOG_DIR", None)
    tests = tuple(dict.fromkeys(test for row in rows for test in (row.test, *row.other_tests)))
    results: dict[MoveSpec, Result] = {}
    baseline_green = sum(run_test(folder, test, environment) is Result.GREEN for test in tests)
    print(f"Baseline green {baseline_green}/{len(tests)}.", flush=True)
    if baseline_green == len(tests):
        originals: dict[Path, bytes] = {}
        for row in rows:
            if isinstance(row.change, CannotMove):
                continue
            try:
                updated = prepare_move(folder, ((row.file, row.change), *row.extra_edits), originals)
            except (OSError, SyntaxError, ValueError) as error:
                print(f"{row.entry_point} {row.row}: {error}", flush=True)
                results[row] = Result.APPLY_FAILED
                continue
            try:
                for source, contents in updated.items():
                    _ = source.write_bytes(contents)
                result = run_test(folder, row.test, environment)
                results[row] = Result.WEAK if result is Result.GREEN else result
            finally:
                for source in updated:
                    _ = source.write_bytes(originals[source])
    print_table(rows, results)
    report_errors = {Result.WEAK, Result.APPLY_FAILED, Result.TIMEOUT, Result.TEST_ERROR}
    return int(baseline_green != len(tests) or any(result in report_errors for result in results.values()))


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--tip", required=True)
    _ = parser.add_argument("--only", default="")
    args = parser.parse_args(argv)
    only = cast(str, args.only)
    new_tests = cast(tuple[MoveSpec, ...], import_module("scripts.lib.step_one_move_specs").ROWS)
    main_tests = cast(tuple[MoveSpec, ...], import_module("scripts.lib.step_one_main_move_specs").ROWS)
    rows = tuple(row for row in (*new_tests, *main_tests) if not only or row.entry_point == only)
    if not rows:
        parser.error(f"Unknown entry point {only!r}")
    tip = subprocess.check_output(
        ["git", "-C", str(CHECKOUT), "rev-parse", "--verify", "--end-of-options",
         f"{cast(str, args.tip)}^{{commit}}"], text=True,
    ).strip()
    print(f"Tip {tip}", flush=True)
    folder = scratch_folder()
    try:
        extract(tip, folder)
        return measure(folder, rows)
    finally:
        remove_scratch(folder)


if __name__ == "__main__":
    import sys

    from scripts.lib.step_one_moves import main as run

    sys.exit(run(sys.argv[1:]))
