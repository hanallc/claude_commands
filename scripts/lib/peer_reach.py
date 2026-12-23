"""Ask the other workstation over SSH without a long wait when it is off.

`run` is the one route for a peer SSH call: it checks the record, runs SSH with
`ssh_options()` and notes the result. The options carry a connection limit from
machines.conf (`peer.connect_seconds`). A call that SSH could not connect leaves a
short record (`peer.not_reached_seconds`). Until the record ends, `run` answers
"not reached" at once, so the next peer call does not wait again. A call that
connects removes the record. A connection lost after it opened leaves no record.

SSH from natedev to the Mac ends with 0 for each command, also for one that failed. So
`confirmed` makes the Mac print the exit code, and `run` returns that code. When the Mac
prints no code, the result is not known, and the answer is the same as after a lost
connection: 255. SSH from the Mac to natedev gives the real code.

A test run keeps no record, so each fixture SSH call runs. test_peer_reach gives
the record a private folder.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.lib import conf, machines, testing_marker
from scripts.lib.atomic_file import write_text_atomic

CONNECT_KEY = "peer.connect_seconds"
NOT_REACHED_KEY = "peer.not_reached_seconds"
SSH_NOT_CONNECTED = 255
NO_EXIT_CODE = "The Mac printed no exit code."
RECORD_FOLDER = "peer_reach"
# SSH prints these lines when it could not open the connection. A connection lost later is not a record.
NOT_CONNECTED = re.compile(r"^ssh: (connect to host |Could not resolve hostname )", re.MULTILINE)


@dataclass(frozen=True)
class NotReached:
    host: str
    reason: str


def _configured() -> conf.ConfigRead:
    # A fixture folder without these keys uses the repository values; a peer call never fails on them.
    return conf.read_or_repository("machines", missing_keys_from_repository=True)


def _seconds(key: str) -> float:
    return _configured().number(key)


def ssh_options() -> list[str]:
    """Return the SSH options of a peer call: no prompt, and the configured connection limit."""
    return ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={max(1, round(_seconds(CONNECT_KEY)))}"]


def _record_folder() -> Path | None:
    """Return the folder of the records, or None in a test run."""
    if testing_marker.active_test_run_folder() is not None:
        return None
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / RECORD_FOLDER


def _record(host: str) -> Path | None:
    folder = _record_folder()
    return None if folder is None else folder / f"{host}.json"


def recent_not_reached(host: str) -> NotReached | None:
    """Return the record of a recent failed connection to host, or None."""
    path = _record(host)
    if path is None:
        return None
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    fields = cast(dict[str, object], value)
    at, reason = fields.get("at"), fields.get("reason")
    if not isinstance(at, (int, float)) or not isinstance(reason, str):
        return None
    if not 0 <= time.time() - at < _seconds(NOT_REACHED_KEY):
        return None
    return NotReached(host, reason)


Reply = tuple[int | None, str, str]
"""The exit code (None after a timeout), stdout and stderr of a peer SSH call."""


def run(host: str, remote: Sequence[str], call: Callable[[list[str]], Reply], *,
        options: Sequence[str] = ()) -> Reply:
    """Run SSH to host through call, or answer (255, "", reason) at once while the host is not reached."""
    if (down := recent_not_reached(host)) is not None:
        return SSH_NOT_CONNECTED, "", down.reason
    def noted(command: list[str]) -> Reply:
        reply = call(command)
        note(host, reply[0], reply[2])
        return reply

    return confirmed(host, ["ssh", *ssh_options(), *options, host], " ".join(remote), noted)


def _ends_with_zero(host: str) -> bool:
    """Tell if SSH to host hides the exit code. Tailscale SSH on the Mac does."""
    name = host.rpartition("@")[2].casefold()
    return any(workstation.platform == "darwin"
               and name in {value.casefold() for value in (workstation.alias, *workstation.host_names)}
               for workstation in machines.workstations(_configured()))


def confirmed(host: str, ssh: Sequence[str], work: str, call: Callable[[list[str]], Reply]) -> Reply:
    """Run work on host through call, and return the exit code of the work."""
    if not _ends_with_zero(host):
        return call([*ssh, work])
    from scripts.mac_test import mac_transport

    def capture(command: list[str]) -> mac_transport.CommandOutput | Reply:
        reply = call(command)
        code, output, errors = reply
        return reply if code is None else mac_transport.CommandOutput(code, output, errors)

    result = mac_transport.run_mac_command(ssh, work, capture, final_marker=True,
                                           marker=mac_transport.MacStatusMarker.APPEND_PEER_EXIT)
    if isinstance(result, mac_transport.MacCommandExited):
        return result.status, result.output.removesuffix("\n"), result.stderr
    if isinstance(result, mac_transport.MacCommandUnconfirmed):
        errors = result.stderr
        if result.ssh_status != SSH_NOT_CONNECTED:
            errors = "\n".join((NO_EXIT_CODE, *errors.splitlines()))
        return SSH_NOT_CONNECTED, result.stdout, errors
    return result


def confirmed_process(host: str, ssh: Sequence[str], work: str,
                      start: Callable[[list[str]], subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    """Run work on host through start, and return the process result with the exit code of the work."""
    def call(command: list[str]) -> Reply:
        done = start(command)
        return done.returncode, done.stdout, done.stderr or ""

    code, output, errors = confirmed(host, ssh, work, call)
    assert code is not None
    return subprocess.CompletedProcess([*ssh, work], code, output, errors)


def note(host: str, returncode: int | None, errors: str) -> None:
    """Record a failed connection, or remove the record after a connection.

    Exit 255 with an SSH connect error is a failed connection. Exit 255 after a lost connection keeps
    no record, so a retry runs.
    """
    path = _record(host)
    if path is None or returncode is None:
        return
    try:
        failed = NOT_CONNECTED.search(errors) if returncode == SSH_NOT_CONNECTED else None
        if failed is not None:
            reason = errors[failed.start():].splitlines()[0]
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, json.dumps({"at": time.time(), "reason": reason}))
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass
