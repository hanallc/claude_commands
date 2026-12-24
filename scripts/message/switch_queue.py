"""Move the unread messages of one Codex conversation to its staff member."""

from __future__ import annotations

import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.message import codex_daemon
from scripts.production.staff import StaffId


@dataclass(frozen=True)
class QueuedInput:
    """One message that the conversation accepted before its turn started."""
    message_id: str
    text: str

    def to_json(self) -> dict[str, object]:
        return {"message_id": self.message_id, "text": self.text}

    @classmethod
    def from_json(cls, value: object) -> QueuedInput:
        fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
        message_id, text = fields.get("message_id"), fields.get("text")
        if not isinstance(message_id, str) or not message_id or not isinstance(text, str):
            raise ValueError("the saved queue entry is invalid")
        return cls(message_id, text)


@dataclass(frozen=True)
class QueueUnreadable:
    reason: str


def _saved_input(entry: codex_daemon.AcceptedInput) -> QueuedInput:
    # Text typed in the Codex client can have no message ID. Its text then gives the ID.
    return QueuedInput(entry.message_id or "typed-" + hashlib.sha256(entry.text.encode()).hexdigest(), entry.text)


def read_source_queue(home: Path, session: str) -> tuple[QueuedInput, ...] | QueueUnreadable:
    """Read the messages whose turn did not start. No daemon means no queue."""
    entries = codex_daemon.queued_inputs(codex_daemon.account_daemon(home).socket, session,
                                         timeout=codex_daemon.queue_timeout_seconds())
    if isinstance(entries, codex_daemon.DaemonUnreadable):
        return QueueUnreadable(entries.reason)
    return tuple(map(_saved_input, entries))


def keep_for_member(member: StaffId, entries: tuple[QueuedInput, ...]) -> None:
    """Keep each message once for the staff ID and start its delivery."""
    from scripts.message import send

    if entries:
        send.keep_switched_inputs(member, ((entry.message_id, entry.text) for entry in entries))


def without_received(home: Path, session: str, entries: tuple[QueuedInput, ...]) -> tuple[QueuedInput, ...]:
    """Leave out each message that is in a turn or still in the queue.

    Without a readable daemon, only the transcript can show a started turn. A message that it does not show stays.
    """
    from scripts.message import send

    if not entries:
        return ()
    held = codex_daemon.held_inputs(codex_daemon.account_daemon(home).socket, session,
                                    timeout=codex_daemon.queue_timeout_seconds())
    if isinstance(held, codex_daemon.DaemonUnreadable):
        print(f"anomaly: {session}: checked the unread messages in the transcript only: {held.reason}", file=sys.stderr)
        return tuple(entry for entry in entries if send.codex_batch_pane_received(
            send.CodexBatchPaneTarget(thread=session, text=entry.text), final=True)
            is not codex_daemon.BatchReceipt.RECEIVED)
    received = {_saved_input(item).message_id for item in held}
    return tuple(entry for entry in entries if entry.message_id not in received)
