"""Check that a program that only waits keeps to the wait memory limit (List 2710).

The limit is config/waits.conf wait_memory_limit_kb: Pss plus swap of one process.
"""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
import threading
import unittest

from scripts.lib import module_budget, waits


def shell_own_memory(pid: str) -> str:
    """Return a shell line that prints Pss plus swap in kB of the process `pid`, a shell word such as $PPID."""
    return f"awk '/^(Pss|Swap):/ {{kb += $2}} END {{print kb}}' \"/proc/{pid}/smaps_rollup\""



def child_named(pid: int, program: str) -> int:
    """Return the pid of the first child of the fixture process `pid` that runs as `program`."""
    for child in Path(f"/proc/{pid}/task/{pid}/children").read_text().split():
        if Path(f"/proc/{child}/comm").read_text().strip() == program:
            return int(child)
    raise LookupError(f"process {pid} has no child {program}")


@dataclass
class WaiterPeak:
    """The largest Pss plus swap seen and each program name the waiter ran as."""

    peak_kb: int = 0
    samples: int = 0
    programs: set[str] = field(default_factory=set[str])


@contextmanager
def sampled(pid: int, interval: float = 0.005) -> Generator[WaiterPeak]:
    """Sample Pss plus swap of `pid` until the block ends or the process ends."""
    peak = WaiterPeak()
    done = threading.Event()

    def sample() -> None:
        while not done.is_set():
            try:
                memory = module_budget.process_memory(pid)
                program = Path(f"/proc/{pid}/comm").read_text().strip()
            except (FileNotFoundError, ProcessLookupError):
                return
            peak.samples += 1
            peak.peak_kb = max(peak.peak_kb, memory.pss_kb + memory.swap_kb)
            peak.programs.add(program)
            _ = done.wait(interval)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        yield peak
    finally:
        done.set()
        sampler.join()


def assert_waiter_memory(test: unittest.TestCase, peak: WaiterPeak, name: str) -> None:
    """Fail when the waiter used more than the limit or ran as Python."""
    limit = waits.wait_memory_limit_kb()
    test.assertGreater(peak.samples, 0, f"{name}: no memory sample")
    test.assertLessEqual(peak.peak_kb, limit, f"{name} uses {peak.peak_kb} kB; waits.conf wait_memory_limit_kb={limit}")
    test.assertFalse([program for program in peak.programs if "python" in program.lower()],
                     f"{name} ran as {sorted(peak.programs)}")
    print(f"{name} peak Pss plus swap {peak.peak_kb} kB, limit {limit} kB")


def assert_shell_samples(test: unittest.TestCase, samples: Path, name: str) -> None:
    """Fail when a shell fixture saved no sample or a sample above the limit."""
    limit = waits.wait_memory_limit_kb()
    values = [int(line) for line in samples.read_text().split()]
    test.assertTrue(values, f"{name}: no memory sample")
    peak = max(values)
    test.assertLessEqual(peak, limit, f"{name} uses {peak} kB; waits.conf wait_memory_limit_kb={limit}")
    print(f"{name} peak Pss plus swap {peak} kB, limit {limit} kB")
