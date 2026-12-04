"""Bound the showrunner guard's enrollment and discovery reads."""
from __future__ import annotations

import signal
import time
from collections.abc import Generator
from contextlib import contextmanager
from threading import current_thread, main_thread

ENROLLMENT_TIMEOUT = "The local enrollment check exceeded its deadline."
HOOK_IO_OVERHEAD_SECONDS = 5


class EnrollmentDeadline(BaseException):
    """Send an expired read deadline past the handlers for staff and document errors."""


def can_set_alarm() -> bool:
    return current_thread() is main_thread() and not any(signal.getitimer(signal.ITIMER_REAL))


@contextmanager
def enrollment_read_limit(deadline: float) -> Generator[None]:
    """Bound enrollment reads without changing an active caller timer."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise EnrollmentDeadline(ENROLLMENT_TIMEOUT)
    if not can_set_alarm():
        yield
        return

    active = True

    def expire(signum: int, frame: object) -> None:
        del signum, frame
        if active:
            raise EnrollmentDeadline(ENROLLMENT_TIMEOUT)

    handler = signal.signal(signal.SIGALRM, expire)
    try:
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, remaining)
            yield
        finally:
            active = False
    finally:
        # Discard an alarm that arrives before the previous handler is restored.
        _ = signal.signal(signal.SIGALRM, signal.SIG_IGN)
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, 0)
        finally:
            _ = signal.signal(signal.SIGALRM, handler)
