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


def take_prepared_gate_handoff() -> bool:
    """Consume the pipe token passed to the prepared gate."""
    # The pipe binds the checkout handoff to the child. The gate checks placement separately.
    try:
        reader = int(os.environ.pop(PREPARED_GATE_FD, "0"))
        if reader < 3 or not stat.S_ISFIFO(os.fstat(reader).st_mode):
            return False
        with os.fdopen(reader, "rb", buffering=0) as pipe:
            return pipe.read(32) == f"{os.getpid()}\n".encode("ascii")
    except (OSError, ValueError, OverflowError):
        return False
