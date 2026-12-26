"""Stop and start one mailbox of cargo-courier, and read the list of its messages.

cargo-courier gives the mail back only when it does not work. `mailbox_transfer.py` then stores the waiting messages in send.py.
"""
from __future__ import annotations

import json
import subprocess
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, NotRequired, TypedDict, cast

from scripts.production import courier_index

LIST_FORM = 1
# An attempt in progress must end before the list is complete. cargo-courier gives this exit until then.
PENDING_EXIT = 5
STOP_SECONDS = 120
STOP_PAUSE_SECONDS = 1
# The time for one start of the program.
COMMAND_SECONDS = 60


class CourierMoveFailed(OSError):
    """cargo-courier did not stop or start the mailbox, so its owner must not change."""


class MessageState(StrEnum):
    """The state of one message in a stopped mailbox."""

    WAITING = "waiting"
    # The member can have this message. No program sends it again.
    UNCERTAIN = "uncertain"
    FAILED = "failed"


class _Identity(TypedDict):
    kind: Literal["staff", "session", "unavailable"]
    staff_id: NotRequired[str]
    native_id: NotRequired[str]


_Sender = TypedDict("_Sender", {"name": str, "identity": _Identity})
_Message = TypedDict("_Message", {"id": str, "from": _Sender, "sent_at": str, "priority": str, "body": str})


class _ListStart(TypedDict):
    form: int
    mailbox: str
    waiting: int
    uncertain: int
    failed: int


class _WaitingLine(TypedDict):
    kind: Literal["waiting"]
    message: _Message


# `from` is null if cargo-courier cannot read the file of the message. The key of the sender is always there.
_OpenLine = TypedDict("_OpenLine", {"kind": Literal["uncertain", "failed"], "id": str, "from": _Sender | None, "sender_key": str,
                                    "priority": str, "sent_at": str})


@dataclass(frozen=True)
class CourierMessage:
    """One message of a stopped mailbox. Only a waiting one has its text."""

    state: MessageState
    # The ID without hyphens, as send.py writes the ID of a saved message.
    id: str
    sender: str
    # An empty value is an identity that cargo-courier did not know.
    sender_staff_id: str
    sender_native_id: str
    sent_at: datetime
    is_urgent: bool
    text: str = ""


def start_mailbox(mailbox: str) -> None:
    """Let the mailbox take mail. A repeat changes nothing."""
    code, _, errors = _run("start", mailbox)
    if code == PENDING_EXIT:
        raise CourierMoveFailed(f"an earlier delivery of {mailbox} did not end. Run the command again later")
    if code != 0:
        raise CourierMoveFailed(f"cargo-courier did not start {mailbox} (exit {code}): {errors}")


def stop_mailbox(mailbox: str) -> list[CourierMessage]:
    """Stop the mailbox and return its messages in the order of the list. A repeat returns the same list.

    A mailbox that did not exist is then stopped too, so no send can make it.
    """
    limit = time.monotonic() + STOP_SECONDS
    while True:
        code, output, errors = _run("stop", mailbox)
        if code == 0:
            try:
                return _read_list(mailbox, output)
            except (ValueError, LookupError, TypeError, AttributeError, OverflowError) as error:
                cause = f"the list of {mailbox} is not complete: {error}"
        elif code == PENDING_EXIT:
            cause = f"a delivery of {mailbox} did not end"
        else:
            raise CourierMoveFailed(f"cargo-courier did not stop {mailbox} (exit {code}): {errors}")
        if time.monotonic() >= limit:
            raise CourierMoveFailed(f"{cause}. Run the command again")
        time.sleep(STOP_PAUSE_SECONDS)


def _run(command: Literal["start", "stop"], mailbox: str) -> tuple[int, str, str]:
    try:
        done = subprocess.run([courier_index.find_courier(), "move", command, "--mailbox", mailbox], stdin=subprocess.DEVNULL,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=COMMAND_SECONDS, check=False)
    except subprocess.TimeoutExpired as error:
        raise CourierMoveFailed(f"cargo-courier move {command} did not end in {COMMAND_SECONDS} seconds") from error
    return done.returncode, done.stdout, done.stderr.strip()


def _read_list(mailbox: str, output: str) -> list[CourierMessage]:
    """Read each line. A list that was cut has other counts than its first line."""
    # The text of a message can have line ends that JSON does not escape, and `splitlines` also cuts there.
    first, *lines = output.removesuffix("\n").split("\n")
    start = cast(_ListStart, json.loads(first))
    if start["form"] != LIST_FORM or start["mailbox"] != mailbox:
        raise ValueError(f"form {start['form']} of {start['mailbox']}")
    messages = [_read_line(cast("_WaitingLine | _OpenLine", json.loads(line))) for line in lines]
    counts = Counter(message.state for message in messages)
    expected = {MessageState.WAITING: start["waiting"], MessageState.UNCERTAIN: start["uncertain"],
                MessageState.FAILED: start["failed"]}
    if any(counts[state] != count for state, count in expected.items()):
        raise ValueError("the number of lines is not the number in the first line")
    return messages


def _read_sender_key(key: str) -> _Sender:
    """The sender of a message without a readable file. The key of an unknown sender has only a checksum of its name."""
    kind, _, identity = key.partition(":")
    match kind:
        case "staff":
            return {"name": key, "identity": {"kind": "staff", "staff_id": identity}}
        case "session" | "codex":
            return {"name": key, "identity": {"kind": "session", "native_id": key}}
        case _:
            return {"name": "an unknown sender", "identity": {"kind": "unavailable"}}


def _read_line(line: _WaitingLine | _OpenLine) -> CourierMessage:
    if line["kind"] == "waiting":
        fields = line["message"]
        identity, sender, text = fields["id"], fields["from"], fields["body"]
    else:
        fields = line
        identity, sender, text = line["id"], line["from"] or _read_sender_key(line["sender_key"]), ""
    return CourierMessage(MessageState(line["kind"]), uuid.UUID(identity).hex, sender["name"],
                          sender["identity"].get("staff_id", ""), sender["identity"].get("native_id", ""),
                          datetime.fromisoformat(fields["sent_at"]).astimezone(UTC), fields["priority"] == "urgent", text)
