"""Stop a run on the Mac from its Builds page row, and finish its Mac cleanup.

A Mac run is one mac_queue_run process on natedev. It has no signal handler,
so TERM ends it at once. The queue then ends its placement, and the Mac
command ends when its SSH input closes. The Mac-side cleanup of the run
(its run folder and receipt) normally waits for the next Mac run, so the
state read starts it as soon as the process has ended. No call here waits.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import signal
import threading
from typing import cast

from scripts.build_queue import admission_records
from scripts.lib import process_start
from scripts.mac_test import mac_queue_run

PROC = Path("/proc")
CLEANUP_FAILED = "kill-cleanup-failed"


@dataclass(frozen=True)
class MacQueueRun:
    """The natedev process of a Mac run and the episode that names its claim."""
    pid: int
    start_time: str
    episode: str


@dataclass(frozen=True)
class NoMacStopRoute:
    """The row is not a Mac run with a verified natedev process."""


@dataclass(frozen=True)
class Sent:
    """TERM went to the Mac run process."""


@dataclass(frozen=True)
class MacStopped:
    """The process has ended and the Mac cleanup removed the run folder and receipt."""


@dataclass(frozen=True)
class MacStopping:
    """The process or the Mac cleanup still runs."""


@dataclass(frozen=True)
class MacClaimStays:
    """The Mac cleanup ended and kept the run folder; the claim stays."""


def _runs() -> Path:
    return Path.home() / mac_queue_run.RUNS


def _receipt(episode: str) -> Path:
    return Path.home() / mac_queue_run.RECEIPTS / (episode + ".json")


def _live(route: MacQueueRun, proc: Path) -> bool:
    return process_start.proc_table_start(route.pid, proc) == process_start.Started(route.start_time)


def _receipt_pid(episode: str) -> int | None:
    try:
        saved = cast(dict[str, object], json.loads(_receipt(episode).read_text()))
    except (OSError, ValueError):
        return None
    pid = saved.get("pid")
    return pid if type(pid) is int and saved.get("episode") == episode else None


def mac_stop_route(step: admission_records.RunningStep, reservation: admission_records.Reservation,
                   *, proc: Path = PROC) -> MacQueueRun | NoMacStopRoute:
    """Name the Mac run process when its receipt and its start time confirm it."""
    episode = step.mac_placement.partition("/")[0]
    if (not episode.isalnum() or step.confirmed_guest is not None or step.assignment_target
            or reservation["pid"] <= 1 or not reservation["start_time"].isdecimal()):
        return NoMacStopRoute()
    route = MacQueueRun(reservation["pid"], reservation["start_time"], episode)
    if _receipt_pid(episode) != route.pid or not _live(route, proc):
        return NoMacStopRoute()
    return route


def send_mac_stop(route: MacQueueRun, *, proc: Path = PROC) -> Sent | NoMacStopRoute:
    """Send TERM once to the Mac run process; a reused process id gets no signal."""
    try:
        descriptor = os.pidfd_open(route.pid)
    except ProcessLookupError:
        return NoMacStopRoute()
    try:
        # The descriptor holds the process; the start time then proves it is the same run.
        if not _live(route, proc):
            return NoMacStopRoute()
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGTERM)
        except ProcessLookupError:
            return NoMacStopRoute()
        return Sent()
    finally:
        os.close(descriptor)


_cleanups: dict[str, threading.Thread] = {}
_cleanups_lock = threading.Lock()


def _clean(episode: str, environment: dict[str, str]) -> None:
    mac_queue_run.clean_ended_runs(environment)
    directory = _runs() / episode
    if directory.is_dir():
        (directory / CLEANUP_FAILED).touch()


def _start_cleanup(episode: str, clean: Callable[[str, dict[str, str]], None]) -> None:
    with _cleanups_lock:
        running = _cleanups.get(episode)
        if running is not None and running.is_alive():
            return
        thread = threading.Thread(target=clean, args=(episode, dict(os.environ)),
                                  name=f"mac-kill-cleanup-{episode}", daemon=True)
        _cleanups[episode] = thread
        thread.start()


def _folder_locked(directory: Path) -> bool:
    try:
        descriptor = os.open(directory / "lock", os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(descriptor)


def mac_stop_state(route: MacQueueRun, *, proc: Path = PROC,
                   clean: Callable[[str, dict[str, str]], None] = _clean) -> MacStopped | MacStopping | MacClaimStays:
    """Read the stop without a wait; start the Mac cleanup once the process has ended."""
    if _live(route, proc):
        return MacStopping()
    directory = _runs() / route.episode
    if not directory.exists():
        return MacStopped()
    if (directory / CLEANUP_FAILED).exists():
        return MacClaimStays()
    if not _folder_locked(directory):
        _start_cleanup(route.episode, clean)
    return MacStopping()
