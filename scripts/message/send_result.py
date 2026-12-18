"""Read send.py results without loading delivery code or configuration."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

Outcome = Literal["sent", "skipped", "queued", "failed", "refused", "held", "replaced", "kept", "pending", "retry", "closed", "absent"]
ONE_COPY_WAITS = "one copy waits"
SEND_RETRY_EXIT = 6
SEND_CLOSED_EXIT = 7
SEND_ABSENT_EXIT = 8
EXIT: dict[Outcome, int] = {"sent": 0, "skipped": 0, "queued": 1, "failed": 3, "refused": 2, "held": 4, "replaced": 0, "kept": 0, "pending": 5, "retry": SEND_RETRY_EXIT, "closed": SEND_CLOSED_EXIT, "absent": SEND_ABSENT_EXIT}
OUTCOME_HEADERS: dict[str, Outcome] = {outcome.upper(): outcome for outcome in EXIT}
HANDOFF_HEADER = "SEND_HANDOFF: "
HANDOFF_UNREAD = "the earlier copy has durable acceptance but its handoff is unreadable"
REPEAT_GUARD_DETAIL = "repeat guard: "


class HandoffWait(StrEnum):
    RESUME = "resume"
    BATCH = "batch"
    HELD = "held"
    QUEUED = "queued"


@dataclass(frozen=True)
class OutcomeHeader:
    """The first send result and the payload that follows it."""
    outcome: Outcome
    detail: str
    payload: str
    wait: HandoffWait | None = None

    @property
    def copy_waits(self) -> bool:
        return copy_waits(self.outcome, self.detail)


@dataclass(frozen=True)
class NoOutcomeHeader:
    """The command output contains no send result."""


def parse_outcome(stdout: str) -> OutcomeHeader | NoOutcomeHeader:
    """Read the first outcome header; later headers are payload text."""
    lines = stdout.removesuffix("\n").split("\n")
    for index, line in enumerate(lines):
        word, _, detail = line.partition(": ")
        if word in OUTCOME_HEADERS:
            following = lines[index + 1:]
            wait = None
            if following and following[0].startswith(HANDOFF_HEADER):
                kind = following[0].removeprefix(HANDOFF_HEADER)
                if kind in HandoffWait:
                    wait = HandoffWait(kind)
                    following = following[1:]
            return OutcomeHeader(OUTCOME_HEADERS[word], detail, "\n".join(following), wait)
    return NoOutcomeHeader()


def handoff_wait(header: OutcomeHeader) -> HandoffWait | None:
    """Name the wait when the sender has the words."""
    if header.copy_waits:
        return header.wait
    match header.outcome:
        case "kept":
            return header.wait or HandoffWait.HELD
        case "skipped":
            if header.wait in (HandoffWait.RESUME, HandoffWait.BATCH, HandoffWait.QUEUED):
                return header.wait
        case "queued":
            return HandoffWait.QUEUED
        case _:
            pass
    return None


def repeat_guard_held(header: OutcomeHeader) -> bool:
    """The repeat guard held this copy because the same text already went to the receiver."""
    return header.outcome == "held" and header.detail.startswith(REPEAT_GUARD_DETAIL)


@dataclass(frozen=True)
class ConfirmedSendOutcome:
    """The first result header agrees with the command's exit code."""
    header: OutcomeHeader


@dataclass(frozen=True)
class UnconfirmedSendOutcome:
    """The command did not confirm a consistent send result."""


def send_outcome(returncode: int | None, stdout: str) -> ConfirmedSendOutcome | UnconfirmedSendOutcome:
    """Check the first result header against the command's exit code."""
    header = parse_outcome(stdout)
    if isinstance(header, OutcomeHeader) and returncode == EXIT[header.outcome]:
        return ConfirmedSendOutcome(header)
    return UnconfirmedSendOutcome()



def copy_waits(outcome: Outcome, detail: str) -> bool:
    """A peer adds its host name to the result."""
    if outcome != "pending":
        return False
    if detail.startswith("on "):
        detail = detail.partition(": ")[2]
    return detail == ONE_COPY_WAITS


def waiting_copy_result(returncode: int | None, stdout: str) -> bool:
    if returncode != EXIT["pending"]:
        return False
    header = parse_outcome(stdout)
    return isinstance(header, OutcomeHeader) and header.copy_waits


def delivered_or_kept(returncode: int | None, stdout: str, *, accept_skipped: bool = False) -> bool:
    """Accept delivery, a kept copy or an identical waiting copy. Accept skips when the caller permits them."""
    outcome = send_outcome(returncode, stdout)
    if isinstance(outcome, UnconfirmedSendOutcome):
        return False
    result = outcome.header.outcome
    return outcome.header.copy_waits or result in ("sent", "kept") or (accept_skipped and result == "skipped")
