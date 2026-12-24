"""Wait for a killed program, so a slow machine cannot reach the stop limit of a queue place."""
from contextlib import ExitStack, contextmanager, suppress
from collections.abc import Collection, Generator
import os
from pathlib import Path
import select
import signal
from unittest import mock

from scripts.build_queue import queue_place
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import memory_admit


@contextmanager
def wait_for_end(pids: Collection[int]) -> Generator[None]:
    """After the block kills these processes, wait until each one ends."""
    with ExitStack() as cleanup:
        descriptors: list[int] = []
        for pid in pids:
            with suppress(ProcessLookupError):
                descriptors.append(os.pidfd_open(pid))
                _ = cleanup.callback(os.close, descriptors[-1])
        yield
        for descriptor in descriptors:
            if not select.select([descriptor], [], [], TEST_HANG_GUARD_SECS)[0]:
                raise AssertionError("a process did not end after SIGKILL")


def wait_for_empty_scope(scope: Path) -> None:
    """Wait until a killed scope holds no process."""
    while members := memory_admit.scope_members(scope):
        with wait_for_end(members):
            pass


@contextmanager
def killed_programs_end() -> Generator[None]:
    """Make each SIGKILL of a queue place wait until its processes end."""
    send = queue_place.signal_processes

    def send_and_wait(pids: Collection[int], number: signal.Signals) -> None:
        with wait_for_end(pids if number == signal.SIGKILL else ()):
            send(pids, number)

    with mock.patch.object(queue_place, "signal_processes", side_effect=send_and_wait):
        yield
