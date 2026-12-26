#!/usr/bin/env python3
"""Tell nate one time about an alert of cargo-courier that the holder of the alert duty did not get.

cargo-courier saves each alert in the mailbox of that holder, also when the holder does not run. It tells no other person.
Each tick of notifier.sh starts this program while such an alert is late, and one more time after that.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
from pathlib import Path
import sys
import time
from typing import NotRequired, TypedDict, cast

from scripts.alerts import switch
from scripts.lib import atomic_file, conf, file_lock, machines
from scripts.lib.display_text import display_field
from scripts.message import review_hold
from scripts.notify import push_texts
from scripts.production import courier_index, staff

# The row "cargo-courier alert not read" on the Alerts page (scripts/alerts/registry.py).
UNREAD_ALERT = 84
# notifier.sh uses the same time, in minutes.
LATE_SECONDS = 900
# The IDs of the late alerts that nate knows, one on each line. notifier.sh also reads the name of this file.
TOLD = "courier-unread.told"
LOCK = "courier-unread.lock"
PUSH_SECONDS = 30
# The phone shows a short text. The file of the message has the complete one.
ALERT_LENGTH = 160


class _Identity(TypedDict):
    reason: NotRequired[str]


class _Sender(TypedDict):
    identity: _Identity


_Message = TypedDict("_Message", {"from": _Sender, "priority": str, "body": str})


class _Claim(TypedDict):
    """The record of one delivery in cargo-courier."""

    state: str
    messages: list[str]
    retry_at: NotRequired[str | None]


def report_unread(folder: Path, now: float) -> None:
    """Send one push while alerts are late. The end of the condition permits the next one. A failed push is sent again."""
    # A second process has nothing to add, and it must not wait for the push of the first one.
    with file_lock.exclusive(folder / LOCK, wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return
        holder = staff.duty_holder(staff.snapshot(), staff.Duty.MESSAGE_OWNER_NOTICES)
        if isinstance(holder, staff.NoDutyHolder) or not (late := _late_alerts(f"staff-{holder.id}", now)):
            (folder / TOLD).unlink(missing_ok=True)
            return
        told = _read_told(folder)
        new = [alert for alert in late if alert not in told]
        if not new:
            return
        # cargo-courier keeps an alert for a person when no more tries remain. That alert must not hide a later one.
        if not told & late.keys() - _ended_messages(f"staff-{holder.id}"):
            if not switch.allowed(UNREAD_ALERT):
                return
            rendered = push_texts.render("message.courier_alert_unread", machine=machines.this_machine(), holder=holder.name,
                                         alert=display_field(late[new[0]])[:ALERT_LENGTH])
            if not push_texts.send_user_push(rendered, sender=rendered.sender, key=f"courier-unread:{new[0]}",
                                             send_timeout_s=PUSH_SECONDS):
                return
        atomic_file.write_text_atomic(folder / TOLD, "\n".join(late))


def _read_told(folder: Path) -> set[str]:
    try:
        return set((folder / TOLD).read_text(encoding="utf-8").split())
    except FileNotFoundError:
        return set()


def _late_alerts(mailbox: str, now: float) -> dict[str, str]:
    """The text of each alert that waits too long in this mailbox, by its ID. The oldest one is first."""
    if courier_index.read_stop(staff.record_path(), mailbox) is courier_index.MailboxStop.TAKEN:
        # send.py has the messages of this mailbox.
        return {}
    late: list[tuple[float, Path]] = []
    for path in courier_index.pending_folder(mailbox).glob("*.json"):
        try:
            saved = path.stat().st_mtime
        except FileNotFoundError:
            # The holder got the message.
            continue
        if now - saved >= LATE_SECONDS:
            late.append((saved, path))
    alerts: dict[str, str] = {}
    for _saved, path in sorted(late):
        try:
            message = cast(_Message, json.loads(path.read_text(encoding="utf-8")))
            # The notices of cargo-courier for the sender of a message are not urgent.
            if message["from"]["identity"].get("reason") == "service_notice" and message["priority"] == "urgent":
                alerts[path.stem] = message["body"]
        except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
            # cargo-courier reports a damaged file.
            continue
    return alerts


def _ended_messages(mailbox: str) -> set[str]:
    """The IDs of the messages that cargo-courier does not send again. Their files stay for a person."""
    ended: set[str] = set()
    for path in courier_index.delivery_folder(mailbox).glob("*.json"):
        try:
            claim = cast(_Claim, json.loads(path.read_text(encoding="utf-8")))
            if claim["state"] == "uncertain" or claim["state"] == "rejected" and claim.get("retry_at") is None:
                ended.update(claim["messages"])
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            continue
    return ended


def main() -> int:
    try:
        report_unread(review_hold.message_state_directory(), time.time())
    except (OSError, ValueError, conf.Unusable, staff.StaffRefused) as error:
        print(f"courier_unread.py: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
