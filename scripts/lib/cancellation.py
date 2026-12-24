"""Defer cancellation and keep cancellation signals outside helper threads."""
from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum, auto
import signal
import threading
from typing import cast


CANCELLATION_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


class _StopMode(Enum):
    IMMEDIATE = auto()
    DEFERRED = auto()
    INTERRUPTIBLE_WAIT = auto()


class _NoStopRequest(Enum):
    NO_STOP_REQUESTED = auto()


_STOP_MODE = ContextVar("stop_mode", default=_StopMode.IMMEDIATE)
_STOP_REQUEST: ContextVar[BaseException | _NoStopRequest] = ContextVar(
    "stop_request", default=_NoStopRequest.NO_STOP_REQUESTED)


def stop(request: BaseException) -> None:
    """Record a stop in a deferred region or raise it at once."""
    if _STOP_MODE.get() is _StopMode.DEFERRED:
        _ = _STOP_REQUEST.set(request)
        return
    raise request


@contextmanager
def exit_on_signal() -> Generator[None]:
    """Raise the first stop only. Let cleanup finish if another signal arrives."""
    stopping = False

    def request_exit(signum: int, _frame: object) -> None:
        nonlocal stopping
        if not stopping:
            stopping = True
            stop(SystemExit(128 + signum))

    handlers = {sig: signal.getsignal(sig) for sig in CANCELLATION_SIGNALS}
    try:
        with defer_cleanup_signals():
            for sig in handlers:
                _ = signal.signal(sig, request_exit)
        yield
    finally:
        with defer_cleanup_signals():
            for sig, handler in handlers.items():
                _ = signal.signal(sig, handler)


@contextmanager
def deferred_stops() -> Generator[None]:
    """Defer stops so a loop can run its cleanup. Do not yield from the loop."""
    token = _STOP_MODE.set(_StopMode.DEFERRED)
    try:
        yield
    finally:
        # Restore the mode before reading the request so a stop cannot remain in this region.
        _STOP_MODE.reset(token)
        check()


def check() -> None:
    """Raise and clear a recorded stop."""
    if isinstance(request := _STOP_REQUEST.get(), BaseException):
        _ = _STOP_REQUEST.set(_NoStopRequest.NO_STOP_REQUESTED)
        raise request


def interruptible[T](wait: Callable[[], T]) -> T:
    """Raise a recorded stop before the wait. Raise new stops during the wait."""
    previous = _STOP_MODE.get()
    if previous is not _StopMode.DEFERRED:
        return wait()
    try:
        _ = _STOP_MODE.set(_StopMode.INTERRUPTIBLE_WAIT)
        check()
        return wait()
    finally:
        _ = _STOP_MODE.set(previous)


@contextmanager
def defer_cleanup_signals() -> Generator[None]:
    """Keep ownership changes atomic with respect to runner cancellation."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    try:
        _ = signal.pthread_sigmask(signal.SIG_BLOCK, CANCELLATION_SIGNALS)
        yield
    finally:
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def stop_is_pending() -> bool:
    """Tell a blocked cancellation signal that has an effect. An ignored signal also stays pending while blocked."""
    pending = cast("set[int]", signal.sigpending())
    return any(number in pending and signal.getsignal(number) != signal.SIG_IGN for number in CANCELLATION_SIGNALS)


def start_masked_thread(worker: threading.Thread) -> None:
    """Start a thread that blocks cancellation signals for its lifetime."""
    with defer_cleanup_signals():
        worker.start()
