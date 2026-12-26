"""Read the results of send.py and cargo-courier without loading delivery code or configuration."""
from __future__ import annotations

from dataclasses import dataclass, field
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
NOT_ARRIVED_HEADER = "SEND_NOT_ARRIVED: "
ID_HEADER = "SEND_ID: "
STATE_HEADER = "SEND_STATE: "
ACTION_HEADER = "SEND_ACTION: "
HANDOFF_UNREAD = "the earlier copy has durable acceptance but its handoff is unreadable"
REPEAT_GUARD_DETAIL = "repeat guard: "


class HandoffWait(StrEnum):
    RESUME = "resume"
    BATCH = "batch"
    HELD = "held"
    QUEUED = "queued"


class SendState(StrEnum):
    """What cargo-courier knows about the message."""
    SAVED = "saved"
    SUBMITTED = "submitted"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class NoSendState:
    """The result has no state line. send.py never prints one."""


# A result with another pair of header and state is not consistent.
OUTCOME_STATES: dict[Outcome, tuple[SendState, ...]] = {
    "sent": (SendState.SUBMITTED, SendState.CONFIRMED),
    "kept": (SendState.SAVED, SendState.SUBMITTED),
    "pending": (SendState.UNCERTAIN, SendState.UNKNOWN),
    "failed": (SendState.FAILED,),
}


@dataclass(frozen=True)
class OutcomeHeader:
    """The first send result and the payload that follows it."""
    outcome: Outcome
    detail: str
    payload: str
    wait: HandoffWait | None = None
    not_arrived: str = ""
    send_id: str = ""
    state: SendState | NoSendState = field(default_factory=NoSendState)
    action: str = ""


@dataclass(frozen=True)
class NoOutcomeHeader:
    """The command output contains no send result."""


def _take(lines: list[str], header: str) -> str:
    """Remove the first line and return its value if it has the header."""
    return lines.pop(0).removeprefix(header) if lines and lines[0].startswith(header) else ""


def _send_state(word: str) -> SendState | NoSendState:
    """A word that this reader does not know proves nothing, so it counts as unknown."""
    if not word:
        return NoSendState()
    return SendState(word) if word in SendState else SendState.UNKNOWN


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
            not_arrived = _take(following, NOT_ARRIVED_HEADER)
            send_id = _take(following, ID_HEADER)
            state = _send_state(_take(following, STATE_HEADER))
            action = _take(following, ACTION_HEADER)
            return OutcomeHeader(OUTCOME_HEADERS[word], detail, "\n".join(following), wait, not_arrived,
                                 send_id, state, action)
    return NoOutcomeHeader()


def handoff_wait(header: OutcomeHeader) -> HandoffWait | None:
    """Name the wait when the sender has the words."""
    match header.outcome:
        case "kept":
            # cargo-courier names each hold. send.py prints no state, so its KEPT result without a wait is a hold.
            return header.wait or (HandoffWait.HELD if isinstance(header.state, NoSendState) else None)
        case "skipped":
            if header.wait in (HandoffWait.RESUME, HandoffWait.BATCH, HandoffWait.QUEUED):
                return header.wait
        case "queued":
            return HandoffWait.QUEUED
        case _:
            pass
    return None


def accepted_without_proof(header: OutcomeHeader) -> bool:
    """cargo-courier saved or submitted the message, and no record proves that it arrived. Do not send it again."""
    return header.state in (SendState.SAVED, SendState.SUBMITTED)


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
    """Check the first result header against the command's exit code and the state line."""
    header = parse_outcome(stdout)
    if (isinstance(header, OutcomeHeader) and returncode == EXIT[header.outcome]
            and (isinstance(header.state, NoSendState) or header.state in OUTCOME_STATES.get(header.outcome, ()))):
        return ConfirmedSendOutcome(header)
    return UnconfirmedSendOutcome()


def handed_over(returncode: int | None, stdout: str, *, accept_skipped: bool = False) -> bool:
    """The recipient has the message, or durable storage holds it. Use this when the caller only gives a notice.

    Accept skips when the caller permits them.
    """
    outcome = send_outcome(returncode, stdout)
    if isinstance(outcome, UnconfirmedSendOutcome):
        return False
    result = outcome.header.outcome
    return result in ("sent", "kept") or (
        result == "skipped" and (accept_skipped or handoff_wait(outcome.header) is not None))


def received(returncode: int | None, stdout: str, *, accept_skipped: bool = False) -> bool:
    """The recipient has the message. Use this when the next step of the caller depends on the recipient.

    send.py prints no state, so its KEPT result still counts here.
    """
    outcome = send_outcome(returncode, stdout)
    if isinstance(outcome, ConfirmedSendOutcome) and isinstance(outcome.header.state, SendState):
        return outcome.header.state is SendState.CONFIRMED
    return handed_over(returncode, stdout, accept_skipped=accept_skipped)
