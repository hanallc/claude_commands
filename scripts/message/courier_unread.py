#!/usr/bin/env python3
"""Tell nate one time about an alert of cargo-courier that the holder of the alert duty did not get.

cargo-courier saves each alert in the mailbox of that holder, also when the holder does not run. It tells no other person.
notifier.sh starts this program for a new late alert or a missing message that nate knows.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from datetime import datetime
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
# cargo-courier refuses a claim with another state.
CLAIM_STATES = frozenset(("prepared", "submitting", "uncertain", "rejected", "confirmed", "direct"))
# The phone shows a short text. The file of the message has the complete one.
ALERT_LENGTH = 160


class _Identity(TypedDict):
    reason: NotRequired[str]


class _Sender(TypedDict):
    identity: _Identity


_Message = TypedDict("_Message", {"from": _Sender, "priority": str, "body": str})


def report_unread(folder: Path, now: float) -> None:
    """Send one push while alerts are late. The end of the condition permits the next one. A failed push is sent again."""
    # A second process has nothing to add, and it must not wait for the push of the first one.
    with file_lock.exclusive(folder / LOCK, wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return
        duty = conf.read("send").value("courier.alert.duty", staff.Duty, default=staff.Duty.MESSAGE_OWNER_NOTICES,
                                       recover_invalid=False)
        holder = staff.duty_holder(staff.snapshot(), duty)
        if isinstance(holder, staff.NoDutyHolder) or not (late := _late_alerts(f"staff-{holder.id}", now)):
            (folder / TOLD).unlink(missing_ok=True)
            return
        told = _read_told(folder)
        new = [alert for alert in late if alert not in told]
        if not new and told == late.keys():
            return
        # cargo-courier keeps an alert for a person when no more tries remain. That alert must not hide a later one.
        if new and not _still_waiting(f"staff-{holder.id}", told & late.keys()):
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
            # Senders usually get routine notices. The duty holder must read urgent notices even as the sender.
            if message["from"]["identity"].get("reason") == "service_notice" and message["priority"] == "urgent":
                alerts[path.stem] = message["body"]
        except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
            # cargo-courier reports a damaged file.
            continue
    return alerts


def _still_waiting(mailbox: str, known: set[str]) -> bool:
    """A damaged claim can cover any known alert. Permit a new push in that case."""
    if not known:
        return False
    for path in courier_index.delivery_folder(mailbox).glob("*.json"):
        try:
            claim = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            state, messages, retry = claim["state"], claim["messages"], claim["retry_at"]
            if state not in CLAIM_STATES or not isinstance(messages, list) or not messages or not isinstance(retry, str | None):
                return False
            if retry is not None:
                _ = datetime.fromisoformat(retry)
            for message in cast(list[object], messages):
                if not isinstance(message, str) or not message:
                    return False
                if state == "uncertain" or state == "rejected" and retry is None:
                    known.discard(message)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            return False
    return bool(known)


def main() -> int:
    try:
        report_unread(review_hold.message_state_directory(), time.time())
    except (OSError, ValueError, conf.Unusable, staff.StaffRefused) as error:
        print(f"courier_unread.py: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
