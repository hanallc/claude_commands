#!/usr/bin/env python3
"""Run the shutdown CLI on the other workstation over Tailscale SSH."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import shlex
import socket
import subprocess
from threading import Lock
from typing import Literal, TypedDict, final

from scripts.lib.machines import MachineAlias as MachineAlias, MachineNameRefused as MachineNameRefused
from scripts.lib.machines import machine_alias as machine_alias, other_machine as other_machine
from scripts.lib.machines import this_machine as this_machine
from scripts.lib import conf


class TimeLimit(TypedDict):
    kind: Literal["time limit"]
    seconds: float


class WhileLinkAlive(TypedDict):
    kind: Literal["while link alive"]


RemoteCallLimit = TimeLimit | WhileLinkAlive
STANDARD_TIME_LIMIT: TimeLimit = {"kind": "time limit", "seconds": 120.0}
STATUS_STAFF_STDIN = "AGENTS_STATUS_STAFF_STDIN"
STAFF_OWNER = "natedev"


def local_machine() -> str:
    """Return this machine's shutdown-record name."""
    name = socket.gethostname().split(".", 1)[0]
    return name or this_machine()


def is_staff_host() -> bool:
    """Identify the staff host without contacting another machine."""
    name = local_machine()
    if name.casefold() == STAFF_OWNER:
        return True
    with conf.diagnostics(report=False):
        owner = machine_alias(name)
    return isinstance(owner, MachineAlias) and owner.alias == STAFF_OWNER


@final
class RemoteCallCancellation:
    """Stop and reap one SSH child if its caller fails."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._cancelled = False
        self._child: subprocess.Popen[str] | None = None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            child = self._child
            if child is None or child.poll() is not None:
                return
            child.terminate()
            try:
                _ = child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.kill()
                _ = child.wait()

    def run(
        self, command: list[str], stdin: str, timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        with self._lock:
            if self._cancelled:
                return subprocess.CompletedProcess(command, 255, "")
            child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
            self._child = child
        with child:
            try:
                output, errors = child.communicate(stdin, timeout=timeout)
            except BaseException:
                child.kill()
                raise
            return subprocess.CompletedProcess(command, child.returncode, output, errors)


def run_remote(
    args: list[str],
    stdin: str = "",
    limit: RemoteCallLimit = STANDARD_TIME_LIMIT,
    *,
    cancellation: RemoteCallCancellation | None = None,
    propagate_timeout: bool = False,
) -> tuple[int, str]:
    """Read the remote shutdown.py status from its trailer. Report a timeout as exit 255 by default."""
    arguments = " ".join(shlex.quote(argument) for argument in args)
    remote_command = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/agents/shutdown.py"'
    if args[:1] == ["status"] and "--here" in args and stdin:
        remote_command = f"{STATUS_STAFF_STDIN}=1 {remote_command}"
    if arguments:
        remote_command += f" {arguments}"
    remote_command += '; printf "rc=%s\\n" $?'
    try:
        command = ["ssh", "-o", "BatchMode=yes", other_machine(), remote_command]
        timeout = limit["seconds"] if limit["kind"] == "time limit" else None
        if cancellation is None:
            completed = subprocess.run(command, input=stdin, capture_output=True,
                                       text=True, timeout=timeout, check=False)
        else:
            completed = cancellation.run(command, stdin, timeout)
    except subprocess.TimeoutExpired:
        if propagate_timeout:
            raise
        return 255, ""
    except OSError:
        return 255, ""

    output = completed.stdout
    if completed.returncode == 255:
        return 255, output.rstrip("\n")
    lines = output.splitlines()
    trailer = next(
        (index for index in range(len(lines) - 1, -1, -1) if lines[index].startswith("rc=")),
        None,
    )
    if trailer is None:
        return 255, output.rstrip("\n")
    try:
        status = int(lines[trailer].removeprefix("rc="))
    except ValueError:
        return 255, "\n".join(lines[:trailer])
    return status, "\n".join(lines[:trailer])
