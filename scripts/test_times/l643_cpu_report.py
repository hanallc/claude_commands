"""Report CPU use and process starts for one measured AWS gate run."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import statistics
import sys
from typing import TYPE_CHECKING, cast

from scripts.lib.terminal_cells import print_table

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


def python_start(key: str) -> bool:
    program = key.partition(" ")[0]
    return program == "py" or program.startswith(("python", "pypy")) or program.endswith(".py")


def group(key: str) -> str:
    if key.endswith("/process_supervisor.py"):
        return "process_supervisor"
    return "python" if python_start(key) else key.partition(" ")[0]


def report(modules: list[ModuleRun]) -> None:
    audit: Counter[str] = Counter()
    samples: defaultdict[tuple[str, str], list[float]] = defaultdict(list)
    tests: list[tuple[float, str, str]] = []
    total = sum(module["cpu_s"] for module in modules)
    for module in modules:
        programs: defaultdict[str, defaultdict[str, float]] = defaultdict(lambda: defaultdict(float))
        for key, count in module.get("starts", {}).items():
            audit[group(key)] += count
        exits = {row["pid"]: row for row in module.get("python_children", [])
                 if not row["fork"] and row["launch"]}
        for row in exits.values():
            name = group(row["launch"])
            if name in {"python", "process_supervisor"}:
                samples[name, "own"].append(row["cpu_s"])
        for child in module.get("reaped", []):
            name = group(child["program"])
            cpu = child["cpu_s"]
            programs[child["test"]][name] += cpu
            if name in {"python", "process_supervisor"} and child["pid"] in exits:
                continue
            method = "leaf*" if name in {"git", "ssh", "busctl", "systemctl"} else "inclusive"
            samples[name, method].append(cpu)
        for test in module["tests"]:
            if test.get("kind") == "fixture":
                continue
            for key, count in test.get("starts", {}).items():
                audit[group(key)] += count
            label = test["test"]
            counts: defaultdict[str, float] = defaultdict(float)
            for test_id, values in programs.items():
                if test_id == label or test_id.endswith("." + label):
                    for name, seconds in values.items():
                        counts[name] += seconds
            main = " ".join(f"{k}={v:.3f}" for k, v in sorted(counts.items(), key=lambda item: -item[1])[:3])
            tests.append((test.get("child_cpu_s", 0.0), f'{module["suite"]}/{module["module"]} {label}', main))
    print("Attempts", len(modules), "CPU s", total, "missing waits", sum("reaped" not in m for m in modules))
    print("leaf* assumes no descendants. All wait4 values include reaped descendants.")
    for name in ("python", "process_supervisor"):
        values = samples[name, "own"]
        if values:
            print(name, audit[name], len(values), f"{len(values)/max(1, audit[name]):.2%}",
                  statistics.median(values), statistics.mean(values), sum(values), f"{sum(values)/total:.3%}")
    top = sorted(samples.items(), key=lambda item: sum(item[1]), reverse=True)
    print_table(["program", "method", "starts", "samples", "total", "median", "mean"], [
        [name, method, str(audit[name]), str(len(values)), f"{sum(values):.3f}",
         f"{statistics.median(values):.6f}", f"{statistics.mean(values):.6f}"]
        for (name, method), values in top[:25] if values])
    for cpu, label, main in sorted(tests, reverse=True)[:20]:
        print(f"{cpu:.3f}", label, main)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: ./scripts/lib/py scripts/test_times/l643_cpu_report.py RUN_ID")
    report(read_modules(sys.argv[1]))
