"""Read and write exclusive stage times for one selection process."""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal, TypedDict, cast, final

from scripts.lib import process_start as process_identity

from scripts.style.style_reader import json_list, json_object, json_text

STAGE_DIRECTORY = "STYLE_STAGE_TIMES"
ADAPTER_STAGES = ("start", "withdrawal", "proposals", "board", "dirty_paths", "cargo_style", "publication", "other")
AdapterStage = Literal["withdrawal", "proposals", "board", "dirty_paths", "cargo_style", "publication"]
RUST_STAGES = ("request", "ledger", "git", "cache", "facts", "selection", "reply")


class StageTime(TypedDict):
    name: str
    seconds: float


class StageReport(TypedDict):
    schema: int
    total_seconds: float
    stages: list[StageTime]


def _seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid stage duration {value!r}")
    return float(value)


def _read_report(path: Path, names: tuple[str, ...]) -> StageReport:
    value = json_object(cast(object, json.loads(path.read_text(encoding="utf-8"))))
    if value["schema"] != 1:
        raise ValueError(f"{path}: expected stage timing schema 1")
    total = _seconds(value["total_seconds"])
    rows: list[StageTime] = []
    for stage in json_list(value["stages"]):
        row = json_object(stage)
        rows.append({"name": json_text(row["name"]), "seconds": _seconds(row["seconds"])})
    if sorted(row["name"] for row in rows) != sorted(names):
        raise ValueError(f"{path}: unexpected stage names")
    if math.fsum(row["seconds"] for row in rows) > total + 1e-9:
        raise ValueError(f"{path}: stage times exceed the total")
    return {"schema": 1, "total_seconds": total, "stages": rows}


def read_reports(paths: Iterable[Path], names: tuple[str, ...]) -> list[StageReport]:
    return [_read_report(path, names) for path in paths]


def process_start(fallback: float) -> float:
    """Read the process start on Linux in monotonic clock units."""
    try:
        start = process_identity.proc_table_start(os.getpid(), Path("/proc"))
        if not isinstance(start, process_identity.Started):
            return fallback
        ticks = int(start.start)
        boot_time = time.clock_gettime(time.CLOCK_BOOTTIME)
        return min(fallback, time.monotonic() - boot_time + ticks / os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, AttributeError):
        return fallback


@final
class AdapterStageTimes:
    """Measure non-overlapping stages of one Python selection process."""

    def __init__(self, directory: Path, started: float, main_started: float) -> None:
        self.directory = directory
        self.started = started
        self.measured = False
        self.seconds = dict.fromkeys(ADAPTER_STAGES, 0.0)
        self.seconds["start"] = main_started - started

    def call[R, **P](self, name: AdapterStage, action: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
        if name in ("board", "cargo_style"):
            self.measured = True
        started = time.monotonic()
        try:
            return action(*args, **kwargs)
        finally:
            self.seconds[name] += time.monotonic() - started

    def write(self) -> None:
        total = time.monotonic() - self.started
        self.seconds["other"] = max(0.0, total - math.fsum(self.seconds.values()))
        report: StageReport = {"schema": 1, "total_seconds": total, "stages": [
            {"name": name, "seconds": self.seconds[name]} for name in ADAPTER_STAGES]}
        self.directory.mkdir(parents=True, exist_ok=True)
        _ = (self.directory / f"adapter-{os.getpid()}.json").write_text(json.dumps(report) + "\n", encoding="utf-8")
