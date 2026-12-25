"""Decide if the old mailbox of send.py can store or deliver mail for a staff member."""
from __future__ import annotations

from scripts.message import sessions
from scripts.message.address import CODEX_PREFIX, SESSION_PREFIX, SOCKET_PREFIX, USER
from scripts.message.batch_key import DIRECTOR_BATCH_PREFIX
from scripts.production import staff

# A record without this text has no transferred row, so no check must parse the record.
MAILBOX_FIELD = b'"mailbox"'
QUEUE_SESSION_PREFIX = "session-"


class MailboxNotOwned(staff.StaffRefused):
    """The staff row gives the mailbox to another program."""

    def __init__(self, member: staff.StaffRow) -> None:
        super().__init__(f"{member.name} ({member.id}): {owner_fault(member.mailbox_owner)}")
        self.member: staff.StaffRow = member


def owner_fault(owner: staff.MailboxOwner | staff.UnknownMailboxOwner) -> str:
    """Say why send.py cannot use the mailbox."""
    if isinstance(owner, staff.UnknownMailboxOwner):
        return f"the staff row names an unknown mailbox owner: {owner.value!r}"
    return f"the mailbox is transferred to {owner}"


def owns_old_mailbox(member: staff.StaffRow) -> bool:
    return member.mailbox_owner == staff.MailboxOwner.SEND_PY


def owned_by_courier(member: staff.StaffRow) -> bool:
    return member.mailbox_owner == staff.MailboxOwner.CARGO_COURIER


def require_known_owner(member: staff.StaffRow) -> None:
    """Refuse a member whose mail neither send.py nor cargo-courier can deliver."""
    if isinstance(member.mailbox_owner, staff.UnknownMailboxOwner):
        raise MailboxNotOwned(member)


def require_old_mailbox(*targets: staff.StaffRow | str) -> None:
    """Refuse a write to a mailbox that send.py does not own.

    A target is a staff row, a queue key or an address of this write. The check reads the local record again for a
    queue key or an address, so a caller can hold a lock. A target without a row keeps the old mailbox. An absent or
    unreadable record stops no write.
    """
    addresses: list[str] = []
    for target in targets:
        if isinstance(target, str):
            addresses.append(target)
        elif not owns_old_mailbox(target):
            raise MailboxNotOwned(target)
    for member in _members(addresses):
        if not owns_old_mailbox(member):
            raise MailboxNotOwned(member)


def _members(addresses: list[str]) -> list[staff.StaffRow]:
    selected = [address for address in dict.fromkeys(addresses) if address and address != USER]
    if not selected:
        return []
    try:
        if MAILBOX_FIELD not in staff.record_path().read_bytes():
            return []
        found = [_member(address) for address in selected]
    except (OSError, ValueError, staff.StaffRefused):
        return []
    return [member for member in found if isinstance(member, staff.StaffRow)]


def _member(address: str) -> staff.StaffRow | staff.UnresolvedStaffName:
    """Find the row of one address. A native address names the member that has this current session."""
    if address.startswith(SOCKET_PREFIX):
        record = sessions.addressed(address, sessions.live_sessions())
        if record is None:
            return staff.UnresolvedStaffName.UNLISTED
        address = SESSION_PREFIX + record["sessionId"]
    for prefix in (SESSION_PREFIX, CODEX_PREFIX, DIRECTOR_BATCH_PREFIX, QUEUE_SESSION_PREFIX):
        if address.startswith(prefix):
            return staff.local_snapshot().session_member(address.removeprefix(prefix)) or staff.UnresolvedStaffName.UNLISTED
    return staff.local_recipient(address)
