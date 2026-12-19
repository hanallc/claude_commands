"""Report CPU use and process starts for one measured AWS gate run."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import statistics
import sys
from typing import TYPE_CHECKING, cast

from scripts.lib.terminal_cells import print_table, seconds

if TYPE_CHECKING:
    from scripts.test_times.gate_record import ModuleRun


def read_modules(run_id: str) -> list[ModuleRun]:
    folder = Path.home() / ".local/state/buildlog/aws"
    marker = json.dumps(run_id).encode()
    for path in sorted(folder.glob("????-??.jsonl"), reverse=True):
        with path.open("rb") as rows:
            for line in rows:
                if marker not in line:
                    continue
                record = cast(dict[str, object], json.loads(line))
                if record.get("id") == run_id and record.get("kind") == "gate_run":
                    return cast("list[ModuleRun]", record["modules"])
    raise SystemExit(f"No AWS gate record for {run_id} in {folder}")


def report(modules: list[ModuleRun]) -> None:
    startup: defaultdict[str, float] = defaultdict(float)
    fixtures: defaultdict[str, float] = defaultdict(float)
    starts: Counter[str] = Counter()
    estimates: defaultdict[str, float] = defaultdict(float)
    per_test: dict[str, list[int]] = defaultdict(list)
    tests: list[tuple[float, str, dict[str, int]]] = []
    total = own = children = unassigned = 0.0
    missing = 0
    for module in modules:
        name = f"{module['suite']}/{module['module']}"
        total += module["cpu_s"]
        if "startup_cpu_s" not in module:
            missing += 1
            continue
        startup[name] += module["startup_cpu_s"]
        fixtures[name] += sum(row["cpu_s"] for row in module.get("fixtures", []))
        starts.update(module.get("starts", {}))
        for test in module["tests"]:
            if test.get("kind") == "fixture":
                continue
            cpu = test.get("cpu_s", 0.0)
            child = test.get("child_cpu_s", 0.0)
            own += cpu - child
            children += child
            counts = test.get("starts", {})
            tests.append((cpu, f"{name} {test['test']}", counts))
            starts.update(counts)
            count = sum(counts.values())
            if not count:
                unassigned += child
            for program, number in counts.items():
                per_test[program].append(number)
                estimates[program] += child * number / count

    if not startup:
        raise SystemExit("The gate record has no L643 measurements.")
    rest = total - sum(startup.values()) - sum(fixtures.values()) - own - children
    print_table(["CPU source", "CPU s"], [
        ["startup (imports)", seconds(sum(startup.values()))], ["fixtures", seconds(sum(fixtures.values()))],
        ["tests own", seconds(own)], ["tests child", seconds(children)],
        ["rest", seconds(rest)], ["total", seconds(total)]])
    if missing:
        print(f"The rest includes {missing} module attempts without measurements.")
    print(f"Tests without recorded starts used {seconds(unassigned)} child CPU seconds.")
    print("Starts include imports and fixtures. CPU estimates use only starts during tests.\n")
    programs: list[list[str]] = []
    for program, count in starts.most_common():
        samples = per_test[program]
        median = f"{statistics.median(samples):g}" if samples else "—"
        programs.append([str(count), seconds(estimates[program]), str(len(samples)), median, program])
    print_table(["starts", "estimated CPU s", "tests", "median starts per test", "program"], programs, "No starts.")
    for label, totals in (("startup", startup), ("fixture", fixtures)):
        print()
        top = sorted(totals.items(), key=lambda row: row[1], reverse=True)[:30]
        print_table([f"{label} CPU s", "module"], [[seconds(cpu), name] for name, cpu in top])
    print()
    print_table(["CPU s", "module and test", "starts"], [
        [seconds(cpu), name, ", ".join(f"{key} × {n}" for key, n in sorted(counts.items())) or "—"]
        for cpu, name, counts in sorted(tests, key=lambda row: row[0], reverse=True)[:30]], "No tests.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: ./scripts/lib/py scripts/test_times/l643_cpu_report.py RUN_ID")
    report(read_modules(sys.argv[1]))
