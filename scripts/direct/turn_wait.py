"""Name the wait that a director's final line declares, without the imports of the run recorder."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Literal

from scripts.lib.probe_session import PROBE_ENV

type TurnWaitKind = Literal["WaitingForUser", "WaitingForSupplier"]


@dataclass(frozen=True)
class NoTurnWait:
    """The final line declares no wait, or a probe session runs."""


type DeclaredTurnWait = TurnWaitKind | NoTurnWait


def turn_wait_reason(final_message: str) -> str:
    """Return the final line without its status dash."""
    lines = final_message.strip().splitlines()
    return lines[-1].strip().removeprefix("— ") if lines else ""


def declared_turn_wait(final_message: str) -> DeclaredTurnWait:
    """Return the wait kind that the final line declares."""
    if os.environ.get(PROBE_ENV) == "1":
        return NoTurnWait()
    line = turn_wait_reason(final_message).lower()
    if line.startswith(("decision:", "gate:")):
        return "WaitingForUser"
    if line.startswith("blocked: waiting on ") or (line.startswith("blocked:") and re.search(r"\bpause[ds]?\b", line)):
        # A block names its supplier or a pause; any other block is the director's own work and wakes it.
        return "WaitingForSupplier"
    return NoTurnWait()
