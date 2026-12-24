"""End a hook's own work before its caller ends the hook, so its answer arrives."""
from __future__ import annotations

import os
import signal
import time
from contextlib import contextmanager, suppress

TYPE_CHECKING = False

if TYPE_CHECKING:
    from collections.abc import Generator

# A timer of zero seconds never ends.
SHORTEST_SECONDS = 0.001
# Python drops an exception from a cleanup callback, and a cleanup can wait. So the alarm comes again.
REPEAT_SECONDS = 1.0
# The place of the start time after the program name in /proc/self/stat.
START_TIME_FIELD = 19


class OutOfTime(BaseException):
    """The time limit of the hook ended. No `except Exception` of a check can hide it."""


@contextmanager
def time_limit(ends: float) -> Generator[None]:
    """Raise OutOfTime in this work when `time.monotonic()` gets to `ends`. When the alarm does not start, there is no limit."""
    def end(_signal: int, _frame: object) -> None:
        raise OutOfTime

    def set_timer(seconds: float, repeat: float = 0) -> None:
        with suppress(Exception):
            _ = signal.setitimer(signal.ITIMER_REAL, seconds, repeat)

    try:
        previous = signal.signal(signal.SIGALRM, end)
    except Exception:
        yield
        return
    try:
        set_timer(max(ends - time.monotonic(), SHORTEST_SECONDS), REPEAT_SECONDS)
        try:
            yield
        finally:
            set_timer(0)
    finally:
        # An alarm can come just before the timer stops above. The next one is a second later.
        set_timer(0)
        with suppress(Exception):
            _ = signal.signal(signal.SIGALRM, previous)


def process_age() -> float:
    """Return the seconds since this process started. The caller counts a slow start too. Without /proc, return 0."""
    try:
        with open("/proc/self/stat", encoding="utf-8", errors="replace") as stat:
            ticks = int(stat.read().rpartition(")")[2].split()[START_TIME_FIELD])
        return max(0.0, time.clock_gettime(time.CLOCK_BOOTTIME) - ticks / os.sysconf("SC_CLK_TCK"))
    except (OSError, AttributeError, ValueError, IndexError):
        return 0.0
