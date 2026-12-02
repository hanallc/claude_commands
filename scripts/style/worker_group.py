"""Run style work in its own forked process group."""

from __future__ import annotations

import os
import signal
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from scripts.lib import process_group
from scripts.lib.descendants import adopt_descendants


@dataclass(frozen=True)
class StyleWorkerGroup:
    """A worker group and a pipe that closes when the worker exits."""

    pid: int
    ended: IO[bytes]

    def send(self, signum: int) -> None:
        with suppress(ProcessLookupError):
            process_group.send_process_group(self.pid, signum)


def child_process_ids() -> set[int]:
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    return {int(pid) for pid in children.read_text().split()}


def stop_adopted_children() -> None:
    """Stop and reap descendants that left the worker group."""
    while pids := child_process_ids():
        for pid in pids:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        for pid in pids:
            with suppress(ChildProcessError):
                _ = os.waitpid(pid, 0)


@contextmanager
def worker_group(work: Callable[[], None]) -> Generator[StyleWorkerGroup]:
    adopted = adopt_descendants()
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as ended, os.fdopen(write_fd, "wb") as finished:
        pid = os.fork()
        if pid == 0:
            try:
                ended.close()
                os.setpgid(0, 0)
                work()
            finally:
                os._exit(0)
        finished.close()
        worker = StyleWorkerGroup(pid, ended)
        try:
            # Either process can establish the group before the first wait.
            with suppress(ProcessLookupError):
                os.setpgid(pid, pid)
            yield worker
        finally:
            worker.send(signal.SIGKILL)
            _ = os.waitpid(pid, 0)
            if adopted:
                stop_adopted_children()
