"""Run a granted step as a transient user unit, and read its result from systemd (List 2681).

The shell starts the granted command with
`systemd-run --user --pipe --wait -p 'ExecStopPost=/bin/sh -c "exit 1"' --unit <name>`. The failed
stop-post command keeps the ended unit loaded as failed. The queue reads the unit's ExecStart and
its main exit status itself, then removes the unit. So the step result that a
later step fact rests on comes from systemd, not from a status that the caller reports.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
import os
import subprocess
import sys
from typing import cast

from scripts.build_queue import placement

UNIT_PREFIX = "build-step-"
# The wrapper that invoke.sh puts before the step: sh -c SCRIPT PEAK_FILE COMMAND...
WRAPPER_WORDS = 4
# CLD_EXITED from waitid(2): the main process exited by itself; a signal gives another code.
EXITED_CODE = 1
BUS_TIMEOUT_SECONDS = 5


def unit_name(assignment: placement.PlacementAssignment) -> str:
    """The unit name of one attempt; the client and the service derive the same name."""
    key = sha256(f"{assignment.episode}\0{assignment.attempt}".encode()).hexdigest()[:24]
    return f"{UNIT_PREFIX}{key}.service"


@dataclass(frozen=True)
class UnitExit:
    """The unit's main process ended; argv is the ExecStart argv that systemd ran."""
    argv: tuple[str, ...]
    status: int


@dataclass(frozen=True)
class UnitUnread:
    """The queue has no exit of the unit: no such unit, still running, a signal, or an unreadable bus."""
    reason: str


UnitReading = UnitExit | UnitUnread


@dataclass(frozen=True)
class StepUnit:
    """The unit of one granted step and the command that the grant names."""
    name: str
    command: tuple[str, ...]
Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _user_bus_environment() -> dict[str, str]:
    # The queue service is a system unit of the same user; it reaches that user's manager on its bus.
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return {**os.environ, "XDG_RUNTIME_DIR": runtime,
            "DBUS_SESSION_BUS_ADDRESS": os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path={runtime}/bus"}


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False,
                          env=_user_bus_environment(), timeout=BUS_TIMEOUT_SECONDS)


def read(name: str, run: Runner = _run) -> UnitReading:
    """Read the ExecStart argv and the main exit status of the unit from the user manager."""
    try:
        found = run(("busctl", "--user", "--json=short", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                     "org.freedesktop.systemd1.Manager", "GetUnit", "s", name))
        if found.returncode != 0:
            return UnitUnread(found.stderr.strip() or "no such unit")
        path = cast(dict[str, list[str]], json.loads(found.stdout))["data"][0]
        reply = run(("busctl", "--user", "--json=short", "get-property", "org.freedesktop.systemd1", path,
                     "org.freedesktop.systemd1.Service", "ExecStart"))
        if reply.returncode != 0:
            return UnitUnread(reply.stderr.strip() or "no ExecStart")
        # a(sasbttttuii): path, argv, ignore errors, start and exit times, pid, exit code, status.
        entries = cast(dict[str, list[list[object]]], json.loads(reply.stdout))["data"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError) as error:
        return UnitUnread(str(error))
    if len(entries) != 1 or len(entries[0]) != 10:
        return UnitUnread("the unit has no single ExecStart")
    _, argv, _, _, _, exited_at, _, _, code, status = entries[0]
    if not isinstance(argv, list) or not isinstance(exited_at, int) or not isinstance(code, int) or not isinstance(status, int):
        return UnitUnread("unreadable ExecStart")
    if not exited_at:
        return UnitUnread("the unit has not ended")
    if code != EXITED_CODE:
        return UnitUnread("a signal ended the unit")
    return UnitExit(tuple(str(word) for word in cast(list[object], argv)), status)


def ran_command(reading: UnitExit, command: Sequence[str]) -> bool:
    """The unit ran the step wrapper around exactly the granted command."""
    argv = reading.argv
    return (len(argv) == WRAPPER_WORDS + len(command) and argv[1] == "-c"
            and argv[WRAPPER_WORDS:] == tuple(command))


def granted_status(name: str, command: Sequence[str], run: Runner = _run) -> int | None:
    """The exit status of the granted command as systemd saw it, or None when the unit does not prove it."""
    reading = read(name, run)
    return reading.status if isinstance(reading, UnitExit) and ran_command(reading, command) else None


def remove(name: str, run: Runner = _run) -> None:
    """Stop the unit and clear a failed state, so the user manager forgets it."""
    for verb in ("stop", "reset-failed"):
        try:
            result = run(("systemctl", "--user", verb, "--", name))
        except (OSError, subprocess.SubprocessError) as error:
            print(f"memory admission: cannot {verb} step unit {name}: {error}", file=sys.stderr, flush=True)
            return
        if result.returncode != 0 and verb == "stop" and "not loaded" not in result.stderr:
            print(f"memory admission: cannot stop step unit {name}: {result.stderr.strip()}", file=sys.stderr, flush=True)
