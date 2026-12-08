"""Wait for disposable fixture state without a fixed polling delay."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable, Sequence
from pathlib import Path
import errno
import os
import select
import sys
import time
from typing import Protocol

from scripts.lib.release_waiter import RELEASE_CHANGES, IntervalReleasePolling, local_release_waiter
from scripts.lib import inotify
from scripts.lib.process_supervisor import ManagedProcess
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class WatchedProcess(Protocol):
    """A child whose exit ends a wait: a Popen or a forked test child."""

    @property
    def pid(self) -> int: ...


def wait_until(ready: Callable[[], bool], directory: Path, timeout: float = TEST_HANG_GUARD_SECS,
               *, processes: Sequence[WatchedProcess] = (),
               watch_writes: bool = False) -> None:
    deadline = time.monotonic() + timeout
    pidfds: list[int] = []
    status_polls: dict[int, Callable[[], int | None]] = {}
    poll_processes = False
    try:
        for process in processes:
            if isinstance(process, ManagedProcess):
                if process.returncode is None:
                    status_polls[process.status_descriptor] = process.poll
                continue
            try:
                pidfds.append(os.pidfd_open(process.pid))
            except ProcessLookupError:
                # The predicate observes the already-exited child below.
                pass
            except AttributeError:
                poll_processes = True
            except OSError as error:
                if error.errno not in (errno.ENOSYS, errno.ENOTSUP):
                    raise
                poll_processes = True
        mask = RELEASE_CHANGES | inotify.IN_MODIFY if watch_writes else RELEASE_CHANGES
        with local_release_waiter(directory, directory, mask) as events:
            while True:
                # Subscribe before checking: an already completed write is visible,
                # and any write racing the check is queued for the next iteration.
                events.arm()
                if ready():
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"fixture state never became ready under {directory}")
                if isinstance(events, IntervalReleasePolling) or poll_processes:
                    events.wait(min(0.01, remaining))
                else:
                    readable, _, _ = select.select([events.descriptor, *pidfds, *status_polls], [], [], remaining)
                    if not readable:
                        raise TimeoutError(f"fixture state never became ready under {directory}")
                    if events.descriptor in readable:
                        events.wait(0)  # Drain queued directory events before re-arming.
                    for descriptor in readable:
                        if descriptor in pidfds:
                            # A pidfd stays readable after exit. Close it after the first wake.
                            pidfds.remove(descriptor)
                            os.close(descriptor)
                        elif (poll_status := status_polls.get(descriptor)) is not None:
                            # Keep watching until the guardian reports an exit status.
                            if poll_status() is not None:
                                del status_polls[descriptor]
    finally:
        for descriptor in pidfds:
            os.close(descriptor)


def wait_for_file(path: Path) -> None:
    wait_until(path.exists, path.parent)


def wait_for_pid(path: Path, *,
                 processes: Sequence[WatchedProcess] = ()) -> int:
    """Read a pid file once it holds a pid: a writer that does not publish by
    rename leaves the file created and still empty for a moment."""
    wait_until(lambda: path.exists() and path.read_text() != "", path.parent, processes=processes)
    return int(path.read_text())


if __name__ == "__main__":
    wait_for_file(Path(sys.argv[1]))
