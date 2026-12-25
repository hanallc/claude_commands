"""The results that cargo-courier prints, from the tests of its src/outcome.rs and src/send/, with their SEND_ID line."""
from __future__ import annotations

from typing import NamedTuple


class CourierResult(NamedTuple):
    """One result and what its reader learns from it."""
    exit_code: int
    text: str
    wait: str = ""
    accepted: bool = False
    proved: bool = False


ID = "SEND_ID: 0199\n"
ASK = f"{ID}SEND_STATE: unknown\nSEND_ACTION: ask with status\n"

SAVED = CourierResult(0, f"KEPT: saved; the mailbox tries again\n{ID}SEND_STATE: saved\n", accepted=True)
SUBMITTED = CourierResult(
    0, f"SENT: the session of the recipient accepted the message; no record is proved yet\n{ID}SEND_STATE: submitted\n"
    + "SEND_ACTION: do not send again; the session takes the message at its next step. "
    + "status has no record of direct mail\n", accepted=True)
CONFIRMED = CourierResult(
    0, f"SENT: the recipient recorded the message\n{ID}SEND_STATE: confirmed\n", accepted=True, proved=True)
UNCERTAIN = CourierResult(
    5, f"PENDING: the delivery is uncertain\n{ID}SEND_STATE: uncertain\nSEND_ACTION: do not send again; "
    + "the mailbox keeps the message\n")
UNKNOWN = CourierResult(
    5, f"PENDING: the delivery is uncertain\n{ID}SEND_STATE: unknown\nSEND_ACTION: do not send again; "
    + "ask the recipient. status has no record of direct mail\n")
FAILED = CourierResult(3, f"FAILED: the file of the message was lost before the delivery\n{ID}SEND_STATE: failed\n")
HELD = CourierResult(4, f"HELD: a reason\n{ID}")

RESULT_TABLE = (
    SAVED, SUBMITTED, UNCERTAIN, UNKNOWN, FAILED, HELD,
    CourierResult(0, f"KEPT: saved for later\nSEND_HANDOFF: batch\n{ID}SEND_STATE: saved\n"
                  + "SEND_ACTION: Do not send again.\n", "batch", accepted=True),
    CourierResult(0, f"KEPT: saved; due 2026-02-28 17:00\nSEND_HANDOFF: batch\n{ID}SEND_STATE: saved\n",
                  "batch", accepted=True),
    CourierResult(0, f"KEPT: saved; the recipient is paused\nSEND_HANDOFF: resume\n{ID}SEND_STATE: saved\n",
                  "resume", accepted=True),
    CourierResult(0, f"KEPT: saved; due 2026-02-28 17:00\n{ID}SEND_STATE: saved\n", accepted=True),
    CourierResult(0, f"KEPT: the mailbox has the message\n{ID}SEND_STATE: saved\n", accepted=True),
    CourierResult(0, f"KEPT: a delivery has the message\n{ID}SEND_STATE: saved\n", accepted=True),
    CourierResult(0, f"KEPT: saved; another task delivers the message\n{ID}SEND_STATE: saved\n", accepted=True),
    CourierResult(0, f"KEPT: saved; the mailbox continues the delivery\n{ID}SEND_STATE: saved\n", accepted=True),
    CourierResult(0, f"KEPT: saved and submitted; receipt checks continue\n{ID}SEND_STATE: submitted\n", accepted=True),
    CONFIRMED,
    CourierResult(5, f"PENDING: another task stores this message now\n{ASK}"),
    CourierResult(5, f"PENDING: a reason\n{ASK}"),
    CourierResult(5, "PENDING: the mailbox did not take the message and has no record of it; it can be full\n"
                  + f"{ID}SEND_STATE: unknown\nSEND_ACTION: ask with status after 30 seconds; no record then means "
                  + "that the message is not stored\n"),
    CourierResult(3, f"FAILED: a reason\n{ID}SEND_STATE: failed\n"),
    CourierResult(3, f"FAILED: the staff index: no disk\n{ID}SEND_STATE: failed\n"),
    CourierResult(2, f"REFUSED: a reason\n{ID}"),
    # A refused address lookup comes before the ID.
    CourierResult(2, "REFUSED: no staff member has the address `builder`\n"),
)
