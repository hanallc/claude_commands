"""Name the variables that copies.py passes to a gate, so a gate reads them without loading copies.py."""
from __future__ import annotations

import os
import stat

PREPARED_GATE_FD = "BUILDLOG_PREPARED_GATE_FD"
# A gate reads its placement from these. The gate takes them from its own first step.
CALLER_PLACEMENT_VARIABLES = ("BUILDLOG_PLACEMENT_FILE", "BUILDLOG_PLACEMENT_EPISODE", "BUILDLOG_PLACEMENT_SIDECAR")
# copies.py run and a first step export these to their command. A gate that sees them routes
# to the caller's placement, so a test module, which can run gate code, never gets them.
CALLER_ROUTE_VARIABLES = (
    "BUILDLOG_GATE_TARGETS", "BUILDLOG_PREPARED_COPY",
    "BUILDLOG_FIRST_STEP_ASSIGNMENT", "BUILDLOG_FIRST_STEP_ROUTE", "BUILDLOG_FIRST_STEP_SINCE",
    *CALLER_PLACEMENT_VARIABLES,
)


_handed_off = False


def take_prepared_gate_handoff() -> bool:
    """Consume the pipe token passed to the prepared gate."""
    global _handed_off
    # The pipe skips placement. Only the queue can confirm an AWS assignment.
    try:
        reader = int(os.environ.pop(PREPARED_GATE_FD, "0"))
        if reader < 3 or not stat.S_ISFIFO(os.fstat(reader).st_mode):
            return False
        with os.fdopen(reader, "rb", buffering=0) as pipe:
            _handed_off = pipe.read(32) == f"{os.getpid()}\n".encode("ascii")
    except (OSError, ValueError, OverflowError):
        return False
    return _handed_off


def renew_prepared_gate_handoff() -> dict[str, str]:
    """Give a new pipe token to the same process after an exec, when this gate took one.

    An exec keeps the pid, so the token stays the pid. The result is the environment entry for the exec.
    """
    if not _handed_off:
        return {}
    reader, writer = os.pipe()
    with os.fdopen(writer, "wb", buffering=0) as pipe:
        _ = pipe.write(f"{os.getpid()}\n".encode("ascii"))
    os.set_inheritable(reader, True)
    return {PREPARED_GATE_FD: str(reader)}
