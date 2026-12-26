"""Keep the details of the opened List items, so that the page can show an item without a wait for its next read."""
from __future__ import annotations

import os
import sys
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from itertools import pairwise

from scripts.lib import machines
from scripts.production import list_records, record_store, staff
from scripts.review_links import form_nonce
from scripts.review_links.sequence_unlinks import HeldSequenceUnlinks

# A detail that takes longer gets a line in the server log.
SLOW_DETAIL_SECONDS = 1.0


class ScreenshotFailure(StrEnum):
    UNKNOWN = ""
    TIMEOUT = "timeout"
    FIREFOX = "firefox"
    QUEUE = "queue"
    FULL = "full"
    START = "start"
    OUTPUT = "output"
    BROWSER_SENT_NO_COPY = "browser-sent-no-copy"

    def sentence(self, seconds: int) -> str:
        match self:
            case ScreenshotFailure.TIMEOUT:
                return f"{machines.this_machine()} did not finish it in {seconds} seconds."
            case ScreenshotFailure.FIREFOX:
                return f"Firefox on {machines.this_machine()} stopped with an error."
            case ScreenshotFailure.QUEUE:
                return "Too many screenshots waited before it."
            case ScreenshotFailure.FULL:
                return "Too many screenshots were open at that time."
            case ScreenshotFailure.START:
                return f"The screenshot program did not start on {machines.this_machine()}."
            case ScreenshotFailure.OUTPUT:
                return f"Firefox on {machines.this_machine()} gave no usable screenshot."
            case ScreenshotFailure.BROWSER_SENT_NO_COPY:
                return "Your browser did not send a copy of the page."
            case ScreenshotFailure.UNKNOWN:
                return ""


@dataclass(frozen=True)
class UnavailableScreenshot:
    cause: ScreenshotFailure = ScreenshotFailure.UNKNOWN
    seconds: int = 0


NO_SCREENSHOT_FAILURE = UnavailableScreenshot()
type ScreenshotFailures = Mapping[str, UnavailableScreenshot]


@dataclass
class RenderScreenshots:
    """Use one snapshot for a render. Keep the outcomes that the detail shows."""
    failures: ScreenshotFailures
    used: dict[str, UnavailableScreenshot] = field(default_factory=dict)


_screenshots: ContextVar[RenderScreenshots | None] = ContextVar("render_screenshots", default=None)


@contextmanager
def screenshot_view(failures: ScreenshotFailures) -> Generator[RenderScreenshots]:
    view = RenderScreenshots(failures)
    token = _screenshots.set(view)
    try:
        yield view
    finally:
        _screenshots.reset(token)


def screenshot_failure(evidence_key: str, *, detail: bool = True) -> UnavailableScreenshot:
    view = _screenshots.get()
    if view is None:
        return NO_SCREENSHOT_FAILURE
    outcome = view.failures.get(evidence_key, NO_SCREENSHOT_FAILURE)
    if detail:
        view.used[evidence_key] = outcome
    return outcome


def screenshot_version(item: list_records.ListItem) -> tuple[UnavailableScreenshot, ...]:
    native = item.native_question
    if isinstance(native, list_records.NativeQuestionItem) and item.question_kind is list_records.QuestionItemKind.FROM_NATE:
        key = native.source_key
    elif isinstance(report := list_records.ask_report(item), list_records.ListReport):
        key = report.evidence_key
    else:
        return ()
    failure = screenshot_failure(key, detail=False)
    return (failure,) if failure.cause else ()


class DetailSource(StrEnum):
    KEPT_COPY = "kept copy"
    KEPT_RECORDS = "kept records"
    DISK = "disk"
    STILL_READING = "still reading"


@dataclass(frozen=True)
class StepEnd:
    name: str
    time: float
    cpu: float
    process_cpu: float

    @classmethod
    def now(cls, name: str) -> StepEnd:
        return cls(name, time.monotonic(), time.thread_time(), time.process_time())


@dataclass
class DetailSteps:
    """Each step of a read ends where the next one starts. A step with little CPU time waited."""
    _ends: list[StepEnd] = field(default_factory=lambda: [StepEnd.now("start")], init=False)

    @property
    def started(self) -> float:
        return self._ends[0].time

    @property
    def ended(self) -> float:
        return self._ends[-1].time

    def end(self, name: str) -> None:
        """End the current step and give it this name."""
        self._ends.append(StepEnd.now(name))

    def parts(self) -> str:
        """Give the seconds and the CPU seconds of each step, and the CPU seconds of the other threads."""
        steps = ", ".join(f"{end.name} {end.time - start.time:.2f} (CPU {end.cpu - start.cpu:.2f})"
                          for start, end in pairwise(self._ends))
        first, last = self._ends[0], self._ends[-1]
        # The clocks are read one after the other. The value can be a little below zero when the other threads are idle.
        others = max(0.0, last.process_cpu - first.process_cpu - (last.cpu - first.cpu))
        return f"{steps}; CPU of the other threads {others:.2f}"


# The steps of the item read on this thread. Other renders of a detail have no steps.
_steps: ContextVar[DetailSteps | None] = ContextVar("detail_steps", default=None)


@contextmanager
def measured_read() -> Generator[DetailSteps]:
    """Measure the steps of one item read."""
    steps = DetailSteps()
    token = _steps.set(steps)
    try:
        yield steps
        steps.end("release")
    finally:
        _steps.reset(token)


def end_step(name: str) -> None:
    """End a step of a measured item read. Do nothing in other renders."""
    if (steps := _steps.get()) is not None:
        steps.end(name)


@dataclass(frozen=True)
class MissingItem:
    """The List has no item with this key."""


@dataclass(frozen=True)
class ItemDetail:
    """One rendered detail and the facts that decide if a page can show it later."""
    _body: bytes
    _forms: form_nonce.PageForms
    source: DetailSource
    item_stamp: record_store.FileStamp
    linked: bool
    held_unlinks: HeldSequenceUnlinks
    steps: DetailSteps
    screenshots: Mapping[str, UnavailableScreenshot]

    def body(self) -> bytes:
        """Give new form values to each reader, so that two saves from two devices never count as one save."""
        return self._forms.renew(self._body)

    def revision(self) -> str:
        """Identify the text of the detail. The form values do not change it."""
        return sha256(self._forms.without_values(self._body)).hexdigest()

    def shows_saves(self, key: str, started: float, saved_at: float, held_unlinks: HeldSequenceUnlinks) -> bool:
        """Check that this detail has each save of the user. Another change can be absent."""
        if self.held_unlinks != held_unlinks:
            return False
        return started >= saved_at or (not self.linked and self.item_stamp == item_stamp(key))


def item_stamp(key: str) -> record_store.FileStamp:
    keeper, _, identity = key.partition("/")
    return record_store.file_stamp(list_records.item_store(staff.StaffId(keeper)).path(identity))


def report_slow(key: str, request_started: float, source: DetailSource, steps: DetailSteps | None) -> None:
    """Write one line for a slow request. A request that continues a slow read can be short itself."""
    now = time.monotonic()
    slowest = now - request_started if steps is None else max(now - request_started, steps.ended - steps.started)
    if slowest <= SLOW_DETAIL_SECONDS:
        return
    line = f"review-links Studio detail {key}: {now - request_started:.1f} s, {source}, load {os.getloadavg()[0]:.0f}"
    if steps is not None:
        line += (f": before the read {max(0, steps.started - request_started):.2f}, {steps.parts()};"
                 + f" after the read {now - steps.ended:.2f}")
    print(line, file=sys.stderr)
