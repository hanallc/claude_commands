"""Worker exit codes and dispatch results."""
from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    REFUSED = 2
    NO_DONE = 3
    BLOCKED = 4
    STALLED = 5
    BUSY = 6
    KEPT = 7
    UNCERTAIN = 8


class DispatchSubmission(IntEnum):
    """Submission leaves the pass active for its completion hook."""

    SUBMITTED = 0
