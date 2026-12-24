#!/usr/bin/env python3
"""Run the shutdown CLI on the other workstation over Tailscale SSH."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import shlex
import socket
import subprocess
from collections.abc import Callable
from tempfile import TemporaryFile
from threading import Lock
from typing import IO, Literal, TypedDict, cast, final

from scripts.lib.machines import MachineAlias as MachineAlias, MachineNameRefused as MachineNameRefused
from scripts.lib.machines import machine_alias as machine_alias, other_machine as other_machine
from scripts.lib.machines import this_machine as this_machine
from scripts.lib import conf, peer_reach


class TimeLimit(TypedDict):
    kind: Literal["time limit"]
    seconds: float


class WhileLinkAlive(TypedDict):
    kind: Literal["while link alive"]


RemoteCallLimit = TimeLimit | WhileLinkAlive
STANDARD_TIME_LIMIT: TimeLimit = {"kind": "time limit", "seconds": 120.0}
STATUS_STAFF_STDIN = "AGENTS_STATUS_STAFF_STDIN"


def local_machine() -> str:
    """Return this machine's shutdown-record name."""
    name = socket.gethostname().split(".", 1)[0]
    return name or this_machine()


def is_staff_host() -> bool:
    """Check whether the staff record belongs to this process."""
    if os.environ.get("STAFF_FILE"):
        return True
    from scripts.agents.staff_record import OWNER_MACHINE

    with conf.diagnostics(report=False):
        return other_machine() != OWNER_MACHINE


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
                return subprocess.CompletedProcess(command, 255, "", "")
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
    progress: Callable[[str], None] | None = None,
) -> tuple[int, str]:
    """Read the remote shutdown.py status from its trailer. Report a timeout as exit 255 by default."""
    arguments = " ".join(shlex.quote(argument) for argument in args)
    remote_command = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/agents/shutdown.py"'
    if args[:1] == ["status"] and "--here" in args and stdin:
        remote_command = f"{STATUS_STAFF_STDIN}=1 {remote_command}"
    if arguments:
        remote_command += f" {arguments}"
    remote_command += '; printf "rc=%s\\n" $?'
    timeout = limit["seconds"] if limit["kind"] == "time limit" else None

    def call(command: list[str]) -> peer_reach.Reply:
        if progress is not None:
            if stdin or cancellation is not None or timeout is not None:
                raise ValueError("Stream progress only for a call without input or a time limit.")
            return _stream_progress(command, progress)
        if cancellation is None:
            completed = subprocess.run(command, input=stdin, capture_output=True,
                                       text=True, timeout=timeout, check=False)
        else:
            completed = cancellation.run(command, stdin, timeout)
        return completed.returncode, completed.stdout, completed.stderr

    try:
        returncode, output, _ = peer_reach.run(other_machine(), [remote_command], call)
    except subprocess.TimeoutExpired:
        if propagate_timeout:
            raise
        return 255, ""
    except OSError:
        return 255, ""

    if returncode == 255:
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


def _stream_progress(command: list[str], progress: Callable[[str], None]) -> peer_reach.Reply:
    with TemporaryFile(mode="w+t") as errors:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=errors, text=True, errors="replace") as child:
            assert child.stdout is not None
            output: list[str] = []
            for line in cast(IO[str], child.stdout):
                if line.startswith("pause-progress "):
                    progress(line.rstrip("\n"))
                else:
                    output.append(line)
            code = child.wait()
        _ = errors.seek(0)
        return code, "".join(output), errors.read()
