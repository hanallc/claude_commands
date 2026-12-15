"""Ask the other workstation over SSH without a long wait when it is off.

`run` is the one route for a peer SSH call: it checks the record, runs SSH with
`ssh_options()` and notes the result. The options carry a connection limit from
machines.conf (`peer.connect_seconds`). A call that SSH could not connect leaves a
short record (`peer.not_reached_seconds`). Until the record ends, `run` answers
"not reached" at once, so the next peer call does not wait again. A call that
connects removes the record. A connection lost after it opened leaves no record.

A test run keeps no record, so each fixture SSH call runs. test_peer_reach gives
the record a private folder.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.lib import conf, testing_marker
from scripts.lib.atomic_file import write_text_atomic

CONNECT_KEY = "peer.connect_seconds"
NOT_REACHED_KEY = "peer.not_reached_seconds"
SSH_NOT_CONNECTED = 255
RECORD_FOLDER = "peer_reach"
# SSH prints these lines when it could not open the connection. A connection lost later is not a record.
NOT_CONNECTED = re.compile(r"^ssh: (connect to host |Could not resolve hostname )", re.MULTILINE)


@dataclass(frozen=True)
class NotReached:
    host: str
    reason: str


def _seconds(key: str) -> float:
    # A fixture folder without these keys uses the repository values; a peer call never fails on them.
    return conf.read_or_repository("machines", missing_keys_from_repository=True).number(key)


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
    reply = call(["ssh", *ssh_options(), *options, host, *remote])
    note(host, reply[0], reply[2])
    return reply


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
