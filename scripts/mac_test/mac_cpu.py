"""Sample whole-host CPU for native Mac runs."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import cast

from scripts.build_queue.remote_use import BoxCpu, CpuNotReported
from scripts.build_queue.snapshot_codec import parse_snapshot_value, snapshot_value


SAMPLE_PREFIX = "mac host cpu "


@dataclass(frozen=True)
class HostCpuTicks:
    user: int
    system: int
    idle: int
    nice: int


@dataclass(frozen=True)
class HostCpuNotReported:
    """The last reading has no Mac host counters."""


HOST_CPU_NOT_REPORTED = HostCpuNotReported()


@dataclass(frozen=True)
class HostCpuSample:
    ticks: HostCpuTicks
    busy_percent: float | CpuNotReported


def host_sample_source(previous: HostCpuTicks | HostCpuNotReported = HOST_CPU_NOT_REPORTED) -> str:
    """Append this to the Mac reading script after its process scan."""
    before = (previous.user, previous.system, previous.idle, previous.nice) if isinstance(previous, HostCpuTicks) else ()
    return f"""
def report_host_cpu():
    try:
        kernel = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        kernel.mach_host_self.argtypes = []
        kernel.mach_host_self.restype = ctypes.c_uint32
        kernel.host_statistics.argtypes = [ctypes.c_uint32, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_uint32)]
        kernel.host_statistics.restype = ctypes.c_int
    except (OSError, AttributeError):
        return
    # HOST_CPU_LOAD_INFO has four unsigned counters in user, system, idle, nice order.
    ticks = (ctypes.c_uint32 * 4)()
    count = ctypes.c_uint32(len(ticks))
    host = kernel.mach_host_self()
    status = kernel.host_statistics(host, 3, ctypes.cast(ticks, ctypes.POINTER(ctypes.c_int32)), ctypes.byref(count))
    if status or count.value != len(ticks):
        return
    before = {before!r}
    busy = "-"
    if before:
        deltas = [new - old for new, old in zip(ticks, before)]
        total = sum(deltas)
        if min(deltas) >= 0 and total:
            busy = str(100 * (total - deltas[2]) / total)
    counters = " ".join(map(str, ticks))
    print({SAMPLE_PREFIX!r} + counters + " " + busy, file=sys.stderr, flush=True)

report_host_cpu()
"""


def split_host_sample(stderr: str) -> tuple[HostCpuSample | HostCpuNotReported, str]:
    """Remove the optional CPU sample and preserve other SSH diagnostics."""
    samples: list[str] = []
    other: list[str] = []
    for line in stderr.splitlines(keepends=True):
        if line.startswith(SAMPLE_PREFIX):
            samples.append(line.removeprefix(SAMPLE_PREFIX))
        else:
            other.append(line)
    diagnostics = "".join(other)
    if len(samples) != 1:
        return HOST_CPU_NOT_REPORTED, diagnostics
    try:
        user, system, idle, nice, percent = samples[0].split()
        ticks = HostCpuTicks(int(user), int(system), int(idle), int(nice))
        if any(not 0 <= tick < 2**32 for tick in (ticks.user, ticks.system, ticks.idle, ticks.nice)):
            raise ValueError("invalid Mach CPU counters")
        busy = CpuNotReported() if percent == "-" else float(percent)
        if isinstance(busy, float) and not 0 <= busy <= 100:
            raise ValueError("invalid Mac busy percent")
    except ValueError:
        return HOST_CPU_NOT_REPORTED, diagnostics
    return HostCpuSample(ticks, busy), diagnostics


@dataclass(frozen=True)
class MacCpuMeanOnly:
    """The latest refresh has no CPU percentage for this run."""

    average: float


@dataclass(frozen=True)
class MacRunCpu:
    pid: int
    started_at: float
    share: BoxCpu | MacCpuMeanOnly
    samples: int

    def __post_init__(self) -> None:
        if self.samples < 1 or not 0 <= self.share.average <= 100:
            raise ValueError("invalid Mac run CPU history")
        if isinstance(self.share, BoxCpu) and not 0 <= self.share.now <= 100:
            raise ValueError("invalid Mac run CPU history")


@dataclass(frozen=True)
class MacCpuReading:
    ticks: HostCpuTicks | HostCpuNotReported = HOST_CPU_NOT_REPORTED
    runs: tuple[MacRunCpu, ...] = ()

    def update(self, sample: HostCpuSample | HostCpuNotReported, previous_builds: Iterable[tuple[int, float]],
               current_builds: Iterable[tuple[int, float]]) -> MacCpuReading:
        """Use each interval only for runs that span both readings."""
        history = {(run.pid, run.started_at): run for run in self.runs}
        continuing = set(previous_builds)
        runs: list[MacRunCpu] = []
        for pid, started_at in current_builds:
            identity = pid, started_at
            if identity not in continuing:
                continue
            prior = history.get(identity)
            if isinstance(sample, HostCpuSample) and isinstance(sample.busy_percent, float):
                now = sample.busy_percent
                count = prior.samples + 1 if prior is not None else 1
                average = prior.share.average + (now - prior.share.average) / count if prior is not None else now
                runs.append(MacRunCpu(pid, started_at, BoxCpu(now, average), count))
            elif prior is not None:
                runs.append(replace(prior, share=MacCpuMeanOnly(prior.share.average)))
        return MacCpuReading(sample.ticks if isinstance(sample, HostCpuSample) else sample, tuple(runs))

    def share_for(self, pid: int, started_at: float) -> BoxCpu | CpuNotReported:
        return next((run.share for run in self.runs
                     if (run.pid, run.started_at) == (pid, started_at) and isinstance(run.share, BoxCpu)),
                    CpuNotReported())


def reading_record(reading: MacCpuReading) -> object:
    return snapshot_value(reading)


def reading_from_record(value: object) -> MacCpuReading:
    """Keep older and invalid CPU records from hiding the Mac runs."""
    try:
        return cast(MacCpuReading, parse_snapshot_value(value, MacCpuReading))
    except (TypeError, ValueError):
        return MacCpuReading()
