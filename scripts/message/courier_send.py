"""Name one send of cargo-courier and read its result for send.py."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import os
import time
from typing import NotRequired, TypedDict
import uuid

from scripts.lib import conf
from scripts.message.send_result import (
    ACTION_HEADER, HANDOFF_HEADER, ID_HEADER, NOT_ARRIVED_HEADER, STATE_HEADER, HandoffWait, NoSendState, Outcome, SendState,
    UnconfirmedSendOutcome, send_outcome,
)

# The cargo-courier contract allows 5 seconds after the limit.
# Allow 5 more seconds for startup, exit and a slow disk write.
COURIER_EXIT_SECONDS = 10.0
ASK_RECIPIENT = "Ask the recipient if the message arrived. Do not send it again by hand."
COURIER_OUTCOMES: frozenset[Outcome] = frozenset(("sent", "kept", "pending", "failed", "refused", "held"))


class CourierClaim(TypedDict):
    """What a key keeps about its send until cargo-courier gives a result."""

    id: str
    staff_id: str
    text_hash: str
    urgent: bool
    # The line of send.py before the text. It names the worker when the holder gets the message.
    heading: str
    # cargo-courier accepted words of the user. The claim stays until their arrival has a proof.
    accepted: NotRequired[bool]


@dataclass(frozen=True)
class NoHandoff:
    """cargo-courier named no wait for this message."""


@dataclass(frozen=True)
class CourierReport:
    """The lines of cargo-courier that follow its result line."""

    send_id: str
    state: SendState | NoSendState
    action: str
    handoff: HandoffWait | NoHandoff


@dataclass(frozen=True)
class NoCourierReport:
    """cargo-courier did not handle this message."""


@dataclass(frozen=True)
class CourierAnswer:
    """The result of one start of cargo-courier."""

    outcome: Outcome
    detail: str
    report: CourierReport


def new_send_id() -> str:
    """Make a UUID version 7 (RFC 9562). cargo-courier reads the time of the message from it."""
    value = (time.time_ns() // 1_000_000) << 80 | int.from_bytes(os.urandom(10))
    value = value & ~(0xF << 76) | 7 << 76
    return str(uuid.UUID(int=value & ~(3 << 62) | 2 << 62))


def time_limit(timeout: float) -> float:
    """Add COURIER_EXIT_SECONDS to the larger of --timeout and courier.urgent.total_seconds."""
    urgent = conf.read("send").value("courier.urgent.total_seconds", float, default=30.0)
    return max(timeout, urgent) + COURIER_EXIT_SECONDS


def claim_limit(repeat: timedelta | None, timeout: float) -> timedelta:
    """The age at which a claim belongs to an earlier message. `timeout` is the time that the earlier send had.

    A claim does not end during its own two calls, `send` and `status`. Without a window above zero, the limit is
    the age at which cargo-courier refuses the ID.
    """
    if not repeat:
        return timedelta(hours=conf.read("send").value("courier.receipt.keep_hours", int, default=24))
    return max(repeat, timedelta(seconds=2 * time_limit(timeout)))


def unknown_report(send_id: str) -> CourierReport:
    """The report for a message that cargo-courier can have sent."""
    return CourierReport(send_id, SendState.UNKNOWN, ASK_RECIPIENT, NoHandoff())


def read_answer(returncode: int | None, stdout: str, send_id: str) -> CourierAnswer:
    """Read the result lines. Without a usable result line, the program can have sent the message."""
    found = send_outcome(returncode, stdout)
    if isinstance(found, UnconfirmedSendOutcome) or found.header.outcome not in COURIER_OUTCOMES:
        cause = "stopped at the time limit" if returncode is None else f"ended with exit {returncode}"
        return CourierAnswer("pending", f"cargo-courier {cause} without a usable result", unknown_report(send_id))
    header = found.header
    return CourierAnswer(header.outcome, header.detail,
                         CourierReport(header.send_id, header.state, header.action, header.wait or NoHandoff()))


def report_lines(report: CourierReport, not_arrived: str) -> list[str]:
    """The lines after the result line, in the order that send_result.parse_outcome reads."""
    handoff = "" if isinstance(report.handoff, NoHandoff) else report.handoff
    state = "" if isinstance(report.state, NoSendState) else report.state
    return [header + value for header, value in ((HANDOFF_HEADER, handoff), (NOT_ARRIVED_HEADER, not_arrived),
                                                 (ID_HEADER, report.send_id), (STATE_HEADER, state),
                                                 (ACTION_HEADER, report.action)) if value]
