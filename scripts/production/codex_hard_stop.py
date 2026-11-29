"""Stop the live processes of one Codex account on Linux."""
from __future__ import annotations

import math
import os
import select
import signal
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from scripts.herdr.herdr import is_claude_process, proc_root
from scripts.lib import conf, process_start
from scripts.lib.process_stop import ProcessLifetime, pin_process, supported


CLEANUP_HOME_ENV = "CODEX_HARD_STOP_HOME"


class HardStopUnsupported(OSError):
    """This host cannot stop a process through a Linux pidfd."""


class OutsideAccount(Enum):
    NO_LIVE_MATCH = "no live process of this account"


@dataclass(frozen=True)
class ProcessStopFailure:
    pid: int
    reason: str


@dataclass(frozen=True)
class HardStopReport:
    killed: tuple[int, ...]
    failures: tuple[ProcessStopFailure, ...]
    awaiting_exit: tuple[ProcessLifetime, ...] = ()


def _account_process(root: Path, pid: int, home: bytes) -> ProcessLifetime | OutsideAccount:
    entry = root / str(pid)
    if entry.stat().st_uid != os.getuid():
        return OutsideAccount.NO_LIVE_MATCH
    start = process_start.proc_table_start(pid, root)
    if isinstance(start, process_start.Unreadable):
        raise OSError(start.reason)
    if not isinstance(start, process_start.Started):
        return OutsideAccount.NO_LIVE_MATCH
    homes = tuple(value.removeprefix(b"CODEX_HOME=")
                  for value in (entry / "environ").read_bytes().split(b"\0") if value.startswith(b"CODEX_HOME="))
    if any(not os.path.isabs(value) for value in homes):
        raise OSError("CODEX_HOME is relative")
    if len(homes) != 1 or os.path.realpath(homes[0]) != home:
        return OutsideAccount.NO_LIVE_MATCH
    arguments = [os.fsdecode(value) for value in (entry / "cmdline").read_bytes().split(b"\0") if value]
    if not arguments:
        raise OSError("the command line is unavailable")
    if is_claude_process(arguments):
        return OutsideAccount.NO_LIVE_MATCH
    return ProcessLifetime(pid, start.start)


def _stop_account(account: bytes, root: Path, kill: Callable[[ProcessLifetime], None]) -> HardStopReport:
    processes: list[ProcessLifetime] = []
    failures: list[ProcessStopFailure] = []
    for entry in root.iterdir():
        if not entry.name.isascii() or not entry.name.isdecimal() or (pid := int(entry.name)) <= 1:
            continue
        if pid == os.getpid():
            # The quota pass must finish the stop and start record cleanup.
            continue
        try:
            if isinstance(process := _account_process(root, pid, account), ProcessLifetime):
                processes.append(process)
        except FileNotFoundError as error:
            if entry.is_dir():
                failures.append(ProcessStopFailure(pid, f"cannot read process: {error}"))
        except OSError as error:
            failures.append(ProcessStopFailure(pid, f"cannot read process: {error}"))

    killed: list[int] = []
    for process in processes:
        try:
            kill(process)
        except OSError as error:
            failures.append(ProcessStopFailure(process.pid, f"cannot kill process: {error}"))
        else:
            killed.append(process.pid)
    return HardStopReport(tuple(killed), tuple(failures))


def _canonical_home(home: Path) -> bytes:
    if not home.is_absolute():
        raise ValueError("the account home must be absolute")
    return os.path.realpath(os.fsencode(home))


def stop(home: Path, *, root: Path, kill: Callable[[ProcessLifetime], None]) -> HardStopReport:
    """Signal each account match in a snapshot of the process table."""
    return _stop_account(_canonical_home(home), root, kill)


def _wait_until_stopped(task: Path, grace: int) -> None:
    deadline = time.monotonic() + grace
    while True:
        threads = set(task.iterdir())
        if (threads and all(
                any(line.split()[:2] == [b"State:", b"T"] for line in (thread / "status").read_bytes().splitlines())
                for thread in threads) and threads == set(task.iterdir())):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("process stop was not confirmed after SIGSTOP")
        time.sleep(0.01)


def _wait_for_exit(observer: select.poll, pending: dict[int, int], grace: int) -> tuple[ProcessStopFailure, ...]:
    deadline = time.monotonic() + grace
    failures: list[ProcessStopFailure] = []
    while pending:
        timeout = math.ceil(max(0, deadline - time.monotonic()) * 1000)
        ready = observer.poll(timeout)
        if not ready:
            break
        for descriptor, events in ready:
            observer.unregister(descriptor)
            pid = pending.pop(descriptor)
            if not events & (select.POLLIN | select.POLLHUP):
                failures.append(ProcessStopFailure(pid, "pidfd exit check failed"))
        if time.monotonic() >= deadline:
            break
    failures.extend(ProcessStopFailure(pid, "exit not confirmed after SIGKILL") for pid in pending.values())
    return tuple(failures)


def stop_live(home: Path, *, awaiting_exit: tuple[ProcessLifetime, ...] = ()) -> HardStopReport:
    """Stop each pinned process before the final account check."""
    if not supported():
        raise HardStopUnsupported("the host does not support Linux pidfd stop")
    root = proc_root()
    account = _canonical_home(home)
    grace = conf.read("shutdown").whole("kill_grace_seconds")
    observer = select.poll()
    pending: dict[int, ProcessLifetime] = {}
    awaiting = set(awaiting_exit)
    with ExitStack() as pins:
        def kill(process: ProcessLifetime) -> None:
            awaiting.add(process)
            with ExitStack() as pin:
                descriptor = pin.enter_context(pin_process(process))
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                try:
                    _wait_until_stopped(root / str(process.pid) / "task", grace)
                    if _account_process(root, process.pid, account) != process:
                        awaiting.discard(process)
                        raise PermissionError("the process no longer matches the account")
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                except BaseException:
                    with suppress(ProcessLookupError):
                        signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                    raise
                observer.register(descriptor, select.POLLIN)
                pending[descriptor] = process
                _ = pins.enter_context(pin.pop_all())

        report = _stop_account(account, root, kill)
        unconfirmed = _wait_for_exit(observer, {fd: process.pid for fd, process in pending.items()}, grace)
        unconfirmed_pids = {failure.pid for failure in unconfirmed}
        awaiting.difference_update(process for process in pending.values() if process.pid not in unconfirmed_pids)
    remaining = []
    for process in sorted(awaiting, key=lambda process: process.pid):
        start = process_start.proc_table_start(process.pid, root)
        if isinstance(start, process_start.Unreadable) or start == process_start.Started(process.start):
            remaining.append(process)
    return HardStopReport(report.killed, (*report.failures, *unconfirmed), tuple(remaining))
