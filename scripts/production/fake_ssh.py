"""Answer the fake ssh of staff tests: record each call and send an owner call to the warm staff owner.

The fake ssh program and the in-process route of StaffTestCase use the same answer.
Only the standard library and atomic_file load here, so the fake ssh program starts fast.
"""

from __future__ import annotations

import json
import shlex
import socket
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.lib.atomic_file import write_text_atomic

STAFF_COMMAND = ["~/.claude/scripts/lib/py", "~/.claude/scripts/production/staff.py"]
STAFF_SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "Compression=yes"]


@dataclass(frozen=True)
class SshReply:
    """The exit status and output of one fake ssh call."""

    status: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class ColdOwnerCall:
    """No warm owner answers: the caller runs the staff command itself."""

    arguments: list[str]


def owner_forwarded(environment: Mapping[str, str]) -> bool:
    """Tell whether the warm staff owner answers the owner calls."""
    return bool(environment.get("STAFF_TEST_OWNER_PORT")) and not environment.get("STAFF_TEST_LOCK_NOTICE")


def answer(arguments: list[str], environment: Mapping[str, str], directory: str,
           stdin: Callable[[], str], timeout: float | None = None) -> SshReply | ColdOwnerCall:
    """Record the call, then refuse it, forward it to the warm owner, or return it for a cold run."""
    log = Path(environment["STAFF_TEST_SSH_LOG"])
    previous = log.read_text() if log.exists() else ""
    write_text_atomic(log, previous + json.dumps(arguments) + "\n")
    if environment.get("STAFF_TEST_SSH_FAIL"):
        reason = environment.get("STAFF_TEST_SSH_REASON", "ssh: connection refused")
        return SshReply(int(environment.get("STAFF_TEST_SSH_EXIT", "255")), stderr=f"{reason}\n" if reason else "")
    # An older caller sends no compression option.
    target = 4 if arguments[:4] == STAFF_SSH_OPTIONS else 2
    if len(arguments) < target + 2 or arguments[:2] != STAFF_SSH_OPTIONS[:2] or arguments[target] != "natedev":
        return SshReply(1, stderr="unexpected SSH target or options\n")
    command = arguments[target + 1:]
    if len(command) == 1:
        command = shlex.split(command[0])
    if command[:2] != STAFF_COMMAND:
        return SshReply(1, stderr="unexpected remote Python or staff script\n")
    if "--json" not in command[2:]:
        return SshReply(1, stderr="remote staff call requires --json\n")
    if not owner_forwarded(environment):
        return ColdOwnerCall(command[2:])
    request = dict(arguments=[environment["STAFF_TEST_SCRIPT"], *command[2:]], environment=dict(environment),
                   directory=directory, stdin=stdin())
    try:
        with socket.create_connection(("127.0.0.1", int(environment["STAFF_TEST_OWNER_PORT"])), timeout=timeout) as connection:
            with connection.makefile("rwb") as channel:
                _ = channel.write(json.dumps(request).encode() + b"\n")
                channel.flush()
                result = cast(dict[str, object], json.loads(channel.readline()))
    except TimeoutError as error:
        raise subprocess.TimeoutExpired(["ssh", *arguments], timeout or 0.0) from error
    return SshReply(cast(int, result["status"]), cast(str, result["stdout"]), cast(str, result["stderr"]))
