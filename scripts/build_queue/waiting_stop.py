"""Stop a waiting caller of the build queue with one TERM (List 1010).

A waiting caller is the process that holds a place in the natedev memory queue
or in the cloud wait. It has no build or test child yet. One TERM to that one
process ends the wait: the caller runs its own cleanup, and the queue drops the
place when the caller is gone. A copies run leaves the queue and frees its copy
(copies.py term_ends_run); gate.py returns its slots. This module never sends
KILL, because KILL would skip that cleanup.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import signal
import time
from typing import Literal

from scripts.build_queue import admission_protocol as wire, admission_records
from scripts.build_queue.kill_action import NoStopRoute
from scripts.lib import conf, limit_stops, process_start

PROC = Path("/proc")

type WaitingKind = Literal["memory_queue", "cloud_wait"]


@dataclass(frozen=True)
class WaitingCaller:
    """The checked identity of one waiting caller. Plain fields, so a saved kill action can keep it."""
    pid: int
    start_time: str
    # The session that started the run, or no text when the queue row names none.
    owner: str
    kind: WaitingKind


@dataclass(frozen=True)
class Sent:
    """TERM reached the checked caller at this wall clock time."""
    at: float


@dataclass(frozen=True)
class WaitEnded:
    """The caller is gone, so its place leaves the queue at the next read."""


@dataclass(frozen=True)
class Stopping:
    """The caller still runs its cleanup inside the TERM grace time."""


@dataclass(frozen=True)
class CallerSurvived:
    """The caller still runs after the TERM grace time."""
    seconds: float


def waiting_stop_route(reading: admission_records.QueueRead,
                       row: admission_records.WaitingStep | wire.CloudRow) -> WaitingCaller | NoStopRoute:
    """Find the caller identity of a waiting row; a row with no recorded start time has no route."""
    if isinstance(row, wire.CloudRow):
        if not isinstance(row.wait, wire.CloudSlotWait):
            return NoStopRoute()
        caller = WaitingCaller(row.owner.pid, row.owner.start_time, row.identity.session_id, "cloud_wait")
    else:
        start_time = next((waiter["start_time"] for _, waiter in reading.ordered
                           if waiter["pid"] == row.pid and waiter["since"] == row.since), "")
        caller = WaitingCaller(row.pid, start_time, row.session_id, "memory_queue")
    if caller.pid <= 1 or caller.pid == os.getpid() or not caller.start_time.isdecimal():
        return NoStopRoute()
    return caller


def caller_ended(caller: WaitingCaller) -> bool:
    started = process_start.proc_table_start(caller.pid, PROC)
    if isinstance(started, process_start.Started):
        return started.start != caller.start_time
    return isinstance(started, (process_start.Gone, process_start.Zombie))


def caller_running(caller: WaitingCaller) -> bool:
    started = process_start.proc_table_start(caller.pid, PROC)
    return isinstance(started, process_start.Started) and started.start == caller.start_time


def send_waiting_stop(caller: WaitingCaller) -> Sent | WaitEnded | NoStopRoute:
    """Send one TERM to the caller. It never waits."""
    try:
        descriptor = os.pidfd_open(caller.pid)
    except ProcessLookupError:
        return WaitEnded()
    except OSError:
        return NoStopRoute()
    try:
        # The open descriptor holds the process, so this check cannot reach a reused pid.
        if caller_ended(caller):
            return WaitEnded()
        if not caller_running(caller):
            return NoStopRoute()
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGTERM)
        except ProcessLookupError:
            return WaitEnded()
        except OSError:
            return NoStopRoute()
        return Sent(time.time())
    finally:
        os.close(descriptor)


def waiting_stop_state(caller: WaitingCaller, sent: Sent,
                       now: float | None = None) -> WaitEnded | Stopping | CallerSurvived:
    """Read the state after a TERM. It never waits; the grace is shutdown.conf stop_grace_seconds.

    CallerSurvived ends the stop, so it writes one limit stop line for each stop.
    """
    if caller_ended(caller):
        return WaitEnded()
    seconds = (time.time() if now is None else now) - sent.at
    grace = conf.read("shutdown").whole("stop_grace_seconds")
    if seconds >= grace:
        limit_stops.record(limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"), grace,
                           f"waiting {caller.kind} caller (pid {caller.pid}) still ran after SIGTERM")
        return CallerSurvived(seconds)
    return Stopping()
