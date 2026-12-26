"""Measure each step of the server start and of the first Review build."""
from __future__ import annotations

import os
import sys
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

# A restart passes the time of its exec to the new process in this variable.
EXEC_NS = "REVIEW_LINKS_EXEC_NS"


@dataclass
class StartSteps:
    """Each step ends where the next one starts, so the steps add up to the total."""
    start_ns: int
    _ends: list[tuple[str, int]] = field(default_factory=list, init=False)

    @classmethod
    def begin(cls, started_ns: int) -> StartSteps:
        """Start at the exec of a restart, or at started_ns when no restart passed a time."""
        passed = os.environ.pop(EXEC_NS, None)
        if passed is None:
            return cls(started_ns)
        try:
            exec_ns = int(passed)
            if not 0 < exec_ns <= started_ns:
                raise ValueError(f"{passed} is not a time before the start")
        except ValueError as error:
            print(f"review-links start time of the restart: {error}", file=sys.stderr)
            return cls(started_ns)
        steps = cls(exec_ns)
        steps._ends.append(("Python", started_ns))
        return steps

    def end(self, name: str) -> None:
        """End the current step and give it this name."""
        self._ends.append((name, time.time_ns()))

    def parts(self) -> str:
        """Give the name and the seconds of each step."""
        parts: list[str] = []
        before = self.start_ns
        for name, end in self._ends:
            parts.append(f"{name} {(end - before) / 1e9:.2f}")
            before = end
        return ', '.join(parts)

    def line(self) -> str:
        return f"start: {(self._ends[-1][1] - self.start_ns) / 1e9:.2f} s: {self.parts()}"


# The steps of the first Review build. Other builds have no steps.
review_build_steps: ContextVar[StartSteps | None] = ContextVar("review_build_steps", default=None)


def end_build_step(name: str) -> None:
    """End a step of a measured Review build. Do nothing in other builds."""
    if (steps := review_build_steps.get()) is not None:
        steps.end(name)
