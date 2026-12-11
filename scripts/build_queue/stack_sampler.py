"""Sample the stack of a slow call, so the journal names where its time goes (builds 20:11 outage)."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import sys
import threading
import time
from types import FrameType

# The innermost frames of one sample that the journal line keeps.
SAMPLE_DEPTH = 6
SAMPLE_INTERVAL_SECONDS = 0.05


@dataclass
class _Watch:
    thread: int
    sample_from: float
    stacks: Counter[tuple[str, ...]] = field(default_factory=Counter)


def frame_names(frame: FrameType | None, depth: int = SAMPLE_DEPTH) -> tuple[str, ...]:
    """Name the innermost frames as file:function:line, innermost first."""
    names: list[str] = []
    while frame is not None and len(names) < depth:
        code = frame.f_code
        names.append(f"{code.co_filename.rsplit('/', 1)[-1]}:{code.co_name}:{frame.f_lineno}")
        frame = frame.f_back
    return tuple(names)


class StackSampler:
    """One daemon thread samples the watched thread's stack while a call runs past its slow limit."""

    def __init__(self, interval: float = SAMPLE_INTERVAL_SECONDS) -> None:
        self.interval: float = interval
        self.condition: threading.Condition = threading.Condition()
        self.watch: _Watch | None = None
        self.closed: bool = False
        self.thread: threading.Thread = threading.Thread(target=self._run, name="slow request sampler", daemon=True)
        self.thread.start()

    def begin(self, slow_after: float) -> None:
        """Watch the calling thread; samples start after slow_after seconds."""
        with self.condition:
            self.watch = _Watch(threading.get_ident(), time.monotonic() + slow_after)
            self.condition.notify()

    def end(self) -> Counter[tuple[str, ...]]:
        """Stop the watch and return its samples."""
        with self.condition:
            watch, self.watch = self.watch, None
        return watch.stacks if watch is not None else Counter()

    def close(self) -> None:
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join()

    def _run(self) -> None:
        with self.condition:
            while not self.closed:
                watch = self.watch
                if watch is None:
                    _ = self.condition.wait()
                    continue
                delay = watch.sample_from - time.monotonic()
                if delay > 0:
                    _ = self.condition.wait(delay)
                    continue
                frame = sys._current_frames().get(watch.thread)  # pyright: ignore[reportPrivateUsage]
                if frame is not None:
                    watch.stacks[frame_names(frame)] += 1
                _ = self.condition.wait(self.interval)


def sample_summary(stacks: Counter[tuple[str, ...]], count: int = 3) -> str:
    """The most frequent stacks, innermost frame first, for one journal line."""
    return "; ".join(f"{times}x " + " < ".join(stack) for stack, times in stacks.most_common(count))
