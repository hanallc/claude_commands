"""Run one slow read beside a loop that must keep its pace."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from threading import Thread


def start[T](read: Callable[[], T], name: str) -> Future[T]:
    """Run the read in a daemon thread and return its result or its error."""
    result: Future[T] = Future()

    def run() -> None:
        try:
            result.set_result(read())
        except Exception as error:
            result.set_exception(error)

    Thread(target=run, name=name, daemon=True).start()
    return result
