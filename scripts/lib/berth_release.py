"""Read what one `cargo-berth release` call did to a reservation, in the old and the new output contract."""

from __future__ import annotations

import json
from enum import Enum
from typing import cast

# From this output contract version, exit 0 says that the reservation has ended.
# An older version exits 0 also when the reservation stays open.
RELEASE_STATE_CONTRACT = 7
# The reservation stays open, and this is normal: the merge has not come yet.
RELEASE_OPEN = 8
# The reservation stays open because Berth cannot judge it. The payload names the cause.
RELEASE_BLOCKED = 9
REFUSED = 5
ENDED_STATES = frozenset({"ended_now", "already_ended"})


class ReleaseResult(Enum):
    ENDED = "ended"
    OPEN = "open"
    UNCONFIRMED = "unconfirmed"


def _fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def read_reply(stdout: str) -> dict[str, object]:
    """Return the JSON envelope, or no fields when the output is not one."""
    try:
        return _fields(cast(object, json.loads(stdout)))
    except ValueError:
        return {}


def _reservation_state(reply: dict[str, object]) -> object:
    return _fields(reply.get("payload")).get("reservation_state")


def read_result(code: int, reply: dict[str, object]) -> ReleaseResult:
    """Say whether the reservation ended. A code and a state that disagree confirm nothing."""
    version = reply.get("output_contract_version")
    if isinstance(version, int) and version >= RELEASE_STATE_CONTRACT:
        state = _reservation_state(reply)
        if code == 0 and state in ENDED_STATES:
            return ReleaseResult.ENDED
        return ReleaseResult.OPEN if code == RELEASE_OPEN and state == "open" else ReleaseResult.UNCONFIRMED
    if code == 0 and reply.get("status") in ("integrated", "released"):
        return ReleaseResult.ENDED
    return ReleaseResult.OPEN if code == 0 and reply.get("status") == "outstanding" else ReleaseResult.UNCONFIRMED


def ended_before(code: int, stdout: str, stderr: str) -> bool:
    """Whether Berth refused the release because the reservation has ended already."""
    return code == REFUSED and ("already has a final disposition" in stdout + stderr
                                or _reservation_state(read_reply(stdout)) == "already_ended")
