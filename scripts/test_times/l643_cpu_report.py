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
    from scripts.test_times.gate_record import ModuleRun, PythonChild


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


def report(modules: list[ModuleRun]) -> None:
    audit: Counter[str] = Counter()
    children: list[PythonChild] = []
    total = sum(module["cpu_s"] for module in modules)
    for module in modules:
        audit.update(module.get("starts", {}))
        for test in module["tests"]:
            if test.get("kind") != "fixture":
                audit.update(test.get("starts", {}))
        children.extend(module.get("python_children", []))
    starts = sum(count for key, count in audit.items() if python_start(key))
    forks = [row for row in children if row["fork"]]
    lines = [row for row in children if not row["fork"]]
    direct = [row for row in lines if python_start(row["launch"])]
    print("Module attempts without child records:", sum("python_children" not in m for m in modules))
    print("Audit starts:", starts, "exit lines:", len(lines), "matched by PID:", len(direct))
    print("Forks:", len(forks), "CPU s:", sum(row["cpu_s"] for row in forks))
    if not starts or not direct or not total:
        raise SystemExit("No matched child measurements.")
    print(f"Coverage {len(direct) / starts:.2%}, missing {starts - len(direct)}")
    for label, rows in (("Direct Python starts", direct), ("All recorded Python starts", lines)):
        cpu = sorted(row["cpu_s"] for row in rows)
        startup = [row["startup_cpu_s"] for row in rows]
        print(label, len(rows), "CPU s:", sum(cpu), "run CPU s:", total, f"share {sum(cpu) / total:.2%}")
        print("Median", statistics.median(cpu), "mean", statistics.mean(cpu), "p95", cpu[(95 * len(cpu) - 1) // 100])
        print("Startup median", statistics.median(startup), "mean", statistics.mean(startup))
        programs: defaultdict[str, list[float]] = defaultdict(list)
        for row in rows:
            programs[row["program"]].append(row["cpu_s"])
        top = sorted(programs.items(), key=lambda item: sum(item[1]), reverse=True)[:10]
        print_table(["starts", "mean CPU s", "CPU s", "program"], [
            [str(len(values)), f"{statistics.mean(values):.6f}", seconds(sum(values)), name]
            for name, values in top])


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: ./scripts/lib/py scripts/test_times/l643_cpu_report.py RUN_ID")
    report(read_modules(sys.argv[1]))
