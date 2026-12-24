"""Give the answer of Tailscale SSH on the Mac: exit 0, with the exit code of the work in the output."""
from __future__ import annotations

import subprocess
from contextlib import AbstractContextManager
from unittest.mock import patch

from scripts.lib import peer_reach
from scripts.mac_test import mac_transport


def real_exit_codes() -> AbstractContextManager[object]:
    """Let the SSH of the fixture give the exit code itself, for tests of what the caller does with it."""
    return patch.object(peer_reach, "_ends_with_zero", return_value=False)


def hidden_exit_codes() -> AbstractContextManager[object]:
    """Let the SSH of the fixture end with 0 for each command, as Tailscale SSH on the Mac does."""
    return patch.object(peer_reach, "_ends_with_zero", return_value=True)


def printed(status: int, stdout: str = "",
            marker: mac_transport.MacStatusMarker = mac_transport.MacStatusMarker.PEER_EXIT) -> str:
    """Return the output of the work with the exit code that the Mac prints after it."""
    return f"{stdout}\n{marker.value}{status}\n"


def answer(status: int, stdout: str = "", stderr: str = "",
           marker: mac_transport.MacStatusMarker = mac_transport.MacStatusMarker.PEER_EXIT
           ) -> subprocess.CompletedProcess[str]:
    """Return the SSH result of work that ended with status on the Mac."""
    return subprocess.CompletedProcess(["ssh"], 0, printed(status, stdout, marker), stderr)
