"""Read the operating system's process start identity for session and relay lifetimes."""

import math
import os
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from scripts.lib import process_start as process_probe

_process_read_deadline: ContextVar[float] = ContextVar("process_read_deadline", default=math.inf)


@contextmanager
def limit_process_reads(deadline: float) -> Generator[None]:
    """Share one deadline with process reads that take only a PID."""
    token = _process_read_deadline.set(min(deadline, _process_read_deadline.get()))
    try:
        yield
    finally:
        _process_read_deadline.reset(token)


def process_start(pid: int) -> str | None:
    """The process identity stored in session records, in this platform's native units."""
    if sys.platform == "darwin":
        timeout = process_probe.ps_read_timeout(process_probe.ProcessReadDeadline(_process_read_deadline.get()))
        if timeout <= 0:
            return None
        # Claude writes procStart under this locale and zone; other text never matches.
        try:
            result = subprocess.run(
                ("ps", "-o", "lstart=", "-p", str(pid)),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        started = result.stdout.strip()
        return started if result.returncode == 0 and started else None
    try:
        # The kernel can truncate the process name inside a UTF-8 character.
        _, separator, fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")
        if not separator:
            return None
        started = fields.split()[19].decode("ascii")
        return started if started.isdigit() else None
    except (OSError, IndexError, UnicodeDecodeError):
        return None
