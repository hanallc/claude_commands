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
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.lib.atomic_file import write_text_atomic

STAFF_COMMAND = ["~/.claude/scripts/lib/py", "~/.claude/scripts/production/staff.py"]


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


def publication_reply(arguments: list[str], machine: str, root: Path) -> SshReply:
    """Run the staff publication check on private fixture paths."""
    from scripts.agents import remote
    from scripts.production import staff

    if len(arguments) == 4 and arguments[0] == "publication-proof" and arguments[-1] == "--json":
        request = staff.PeerStaffPublication.decode(arguments[1])
        paths: object = [str(path) for path in (*request.locations, request.root, request.destination)]
    elif len(arguments) == 4 and arguments[:2] == ["publication-unmanaged", machine] and arguments[-1] == "--json":
        paths = cast(object, json.loads(arguments[2]))
    else:
        return SshReply(2, stderr="StaffRefused: invalid fixture publication request\n")
    if not isinstance(paths, list) or not all(
        isinstance(path, str) and Path(path).is_relative_to(root) and Path(path).resolve().is_relative_to(root.resolve())
        for path in cast(list[object], paths)
    ):
        return SshReply(2, stderr="StaffRefused: peer publication reads must use a private path\n")
    with (patch.object(remote, "local_machine", return_value=machine),
          redirect_stdout(output := StringIO()), redirect_stderr(errors := StringIO())):
        status = staff.main(arguments)
    return SshReply(status, output.getvalue(), errors.getvalue())


def printed_marker(work: str) -> tuple[str, str]:
    """Split work that prints its exit code from the marker in front of that code. The marker is empty for other work."""
    inner, found, tail = work.rpartition("\n)\nprintf '\\n")
    return (inner.removeprefix("(\n"), tail.partition("%s")[0]) if found and work.startswith("(\n") else (work, "")


def answer(arguments: list[str], environment: Mapping[str, str], directory: str,
           stdin: Callable[[], str], timeout: float | None = None) -> SshReply | ColdOwnerCall:
    """Record the call, then refuse it, forward it to the warm owner, or return it for a cold run."""
    log = Path(environment["STAFF_TEST_SSH_LOG"])
    command, marker = arguments[3:], ""
    if len(command) == 1:
        work, marker = printed_marker(command[0])
        command = shlex.split(work)
    # Peer checks have a separate route from the owner calls in the log.
    if (len(arguments) >= 4 and arguments[:2] == ["-o", "BatchMode=yes"]
            and command[:2] == STAFF_COMMAND and command[2:3] in (["publication-unmanaged"], ["publication-proof"])
            and not environment.get("STAFF_TEST_SSH_FAIL")):
        reply = publication_reply(command[2:], arguments[2], log.parent)
        # SSH to the Mac ends with 0 for each command, so the caller asks the work to print its exit code.
        return SshReply(0, f"{reply.stdout}\n{marker}{reply.status}\n", reply.stderr) if marker else reply
    previous = log.read_text() if log.exists() else ""
    write_text_atomic(log, previous + json.dumps(arguments) + "\n")
    if environment.get("STAFF_TEST_SSH_FAIL"):
        reason = environment.get("STAFF_TEST_SSH_REASON", "ssh: connection refused")
        return SshReply(int(environment.get("STAFF_TEST_SSH_EXIT", "255")), stderr=f"{reason}\n" if reason else "")
    if len(arguments) < 4 or arguments[:3] != ["-o", "BatchMode=yes", "natedev"]:
        return SshReply(1, stderr="unexpected SSH target or options\n")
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
