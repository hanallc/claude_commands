"""The lock descriptors that a gate command passes to each child process.

copies sets the value while it holds the locks of a gate. A process that never runs copies holds no lock.
This module has no imports from the repository, so a script can read the value without loading copies.
"""
from __future__ import annotations

from contextvars import ContextVar

COMMAND_LOCKS: ContextVar[tuple[int, ...]] = ContextVar("gate_command_locks", default=())
