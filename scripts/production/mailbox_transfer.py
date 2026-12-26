"""Move the mailbox of one staff member between send.py and cargo-courier.

start MEMBER                 give the mailbox to cargo-courier, if the old mailbox is empty
rollback MEMBER              give the mailbox back to send.py
rollback MEMBER --take-mail  also take the waiting mail out of a cargo-courier that does not work

MEMBER is a staff name or a staff ID. Each command is safe to run again.
No person writes the field `mailbox` of the staff record by hand, because such a write checks nothing.
Before the first start, each send.py release worker, each detached_runs.py program and each detached account move of
stop_resume.py that loaded send.py without mailbox_guard.py must end. Such a program can still write to the old mailbox.
Before the first start, the hand-over of send.py to cargo-courier must also be on main. A send_later.py timer runs the
send.py of main when it ends. Without the hand-over, send.py refuses its message for a transferred member.
After a rollback without --take-mail, the mail in the mailbox of cargo-courier stays there. cargo-courier delivers it when the member
is active and the route is on. While a message waits there, the staff writer starts its wakes and restores as for a member of
cargo-courier.
The holder of the duty in the setting courier.alert.duty of cargo-courier moves in first and moves back last, because cargo-courier
saves its alerts only for a member of cargo-courier. No person runs `cargo-courier move` by hand: `move start` removes the waiting
messages of a stopped mailbox, and only this program knows that send.py has them.
"""
from __future__ import annotations

import argparse
import inspect
import shlex
import subprocess
import sys
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import NamedTuple, cast

from scripts.accounts import moves
from scripts.agents import remote, stop_resume
from scripts.lib import conf, file_lock, models_registry, peer_reach
from scripts.message import courier_move, mailbox_guard, postmaster, review_hold, send, sessions, switch_queue
from scripts.message.address import CODEX_PREFIX, SESSION_PREFIX, SOCKET_PREFIX, STAFF_PREFIX, USER
from scripts.production import courier_index, staff
from scripts.production.development_roles import base_kind

ROUTE_ON = "on"
ROUTE_OFF = "off"
PEER_ADDRESS = "peer:"
PEER_QUEUE = send.file_name(PEER_ADDRESS)
PARKED_PEER_QUEUE = send.file_name("parked-peer:")
REPLIES = "unresolved-replies"
# An address with one of these prefixes holds a complete ID, so the search knows if a staff member has it now.
NATIVE_PREFIXES = (STAFF_PREFIX, SESSION_PREFIX, CODEX_PREFIX)
REQUESTS = "releases"
# The answer of the other machine has only these fields. It never has the text of a message.
ADDRESS_FIELDS = ("to", "stable_recipient", "relay_sender", "peer_host", "delivered_unconfirmed")
# `scan_mail` adds this field: the address of the saved Claude recipient of the row.
CLAUDE_RECIPIENT = "claude_address"
# The file, the result of the search for the names of the member, and the selected fields. A damaged row has no fields.
FoundRow = tuple[str, bool, dict[str, object]]


class SavedMail(StrEnum):
    """One form of mail in the old mailbox. The refusal shows the value after a count."""

    QUEUED = "queued"
    PEER = "peer copy"
    PARKED_PEER = "parked peer copy"
    UNRESOLVED_REPLY = "unresolved reply"
    UNCONFIRMED = "delivered without confirmation"
    UNREAD_REQUEST = "unread request"
    GROUP = "group file"
    PAUSE = "pause file"
    RESUME = "resume message"
    CLAIM = "open claim"
    RESERVATION = "delivery reservation"


def list_files(folder: Path, suffix: str) -> list[Path]:
    """List the files with this suffix. Only an absent folder is empty: an unreadable one raises an error, which Path.glob hides."""
    try:
        return sorted(path for path in folder.iterdir() if path.name.endswith(suffix))
    except FileNotFoundError:
        return []


def scan_mail(state: Path, identity: str, names: Sequence[str], fields: Sequence[str]) -> Iterator[FoundRow]:
    """Find each request for the member, and each saved row with its result of the search for the names. Change nothing.

    A row without a name can still be for the member, because an address has more than one form. The caller finds its member.
    A damaged row without a name is not in the result.
    """
    # The release worker saves the recovered mail before it removes the request, so the requests come first.
    for path in list_files(state / "releases", ".json"):
        with suppress(FileNotFoundError):
            text = path.read_text(encoding="utf-8", errors="replace")
            request = send.as_list(send.loads(text))
            if request[1:3] == [identity, "--unread"] or not request and identity in text:
                yield str(path), True, {}
    for folder in ("queue", "unresolved-replies"):
        for path in list_files(state / folder, ".jsonl"):
            for line in filter(str.strip, path.read_text(encoding="utf-8", errors="replace").split("\n")):
                # send.py writes only ASCII. A replacement character shows damage, also in a row that is still JSON.
                row = send.as_dict(None if "\N{REPLACEMENT CHARACTER}" in line else send.loads(line))
                row = send.as_dict(row.get("run_result_v1") or row.get("receipt_message")) or row
                found = {field: row[field] for field in fields if field in row}
                saved = send.as_dict(row.get("claude_recipient"))
                if owner := send.as_str(saved.get("staff_id")):
                    found["claude_address"] = f"staff:{owner}"
                elif conversation := send.as_str(saved.get("conversation")):
                    found["claude_address"] = f"session:{conversation}"
                addresses = (path.name, row.get("to"), row.get("stable_recipient"), saved.get("conversation"),
                             saved.get("staff_id"), f"uds:{send.as_dict(saved.get('generation')).get('socket')}")
                # A damaged row can still be mail for this member.
                is_named = (any(address in names for address in addresses)
                            or not found and any(name.casefold() in line.casefold() for name in names))
                is_open_reply = folder == "unresolved-replies" and "stable_recipient" not in row
                if is_open_reply and found and "relay_sender" not in row:
                    # Only the machine of the reply has the record of its relay process.
                    found["relay_sender"] = send.relay_sender(send.as_str(row.get("to")))
                if is_named or is_open_reply or found:
                    yield str(path), is_named, found


def scan_groups(member: staff.StaffRow) -> Iterator[SavedMail]:
    """Find each group of review messages that waits for the member. An unreadable folder raises an error."""
    identity, session = member.id, member.current_session
    directors = review_hold.scan_director_batches()
    directors.require_complete()
    keys = {review_hold.BatchRecipientKey(identity), review_hold.BatchRecipientKey(session),
            *map(review_hold.BatchRecipientKey.director, (session, *directors.conversations_for(identity, session))),
            *review_hold.staff_legacy_review_keys(identity, session, require_readable=True)}
    for key in keys:
        if review_hold.reservation_snapshot(key).saved:
            yield SavedMail.GROUP


def scan_pause(member: staff.StaffRow) -> Iterator[SavedMail]:
    """Find the messages of a pause, and a resume message that the member did not accept."""
    files = {review_hold.PauseFiles(member.id, "").path}
    pause = review_hold.director_pause(member, directory=send.STATE)
    if isinstance(pause, review_hold.DirectorPauseHold):
        # An older pause file has the name of its resume key.
        files.add(pause.sealed_path.with_suffix("").with_suffix(".held.md"))
        if not isinstance(pause.stage, review_hold.PausedDirector):
            yield SavedMail.RESUME
    for path in files:
        if path.exists():
            yield SavedMail.PAUSE


def scan_attempts(member: staff.StaffRow, names: Collection[str]) -> Iterator[SavedMail]:
    """Find each delivery to the member that has no result."""
    membership = staff.local_snapshot()
    for state in send.read_key_states(require_readable=True).values():
        for recipient, attempt in send.pending_deliveries(state, include_failed=False).items():
            mailbox = send.as_dict(attempt.get("recipient"))
            parts = (("session:", mailbox.get("conversation")), ("staff:", mailbox.get("staff_id")),
                     ("uds:", send.as_dict(mailbox.get("generation")).get("socket")))
            addresses = {recipient, attempt.get("codex_pane_logical_recipient", ""),
                         *(prefix + value for prefix, part in parts if (value := send.as_str(part)))}
            if not is_open(attempt):
                continue
            targets = [send.resolve_staff_recipient(address, membership) for address in addresses if address]
            if not addresses.isdisjoint(names) or member.id in {row.id for row in targets if isinstance(row, staff.StaffRow)}:
                yield SavedMail.RESERVATION if "postmaster" in attempt else SavedMail.CLAIM


def is_open(attempt: send.PendingDelivery) -> bool:
    """An attempt is open until its time limit, or while the postmaster has its entry and no result."""
    reservation = attempt.get("postmaster")
    if reservation is not None and reservation["stage"] == "resolved":
        return False
    if send.now() - datetime.fromisoformat(attempt["started"]) < timedelta(seconds=attempt["limit_seconds"]):
        return True
    return (reservation is not None and reservation["stage"] == "publishing"
            and isinstance(postmaster.receipt(send.STATE, reservation["entry_id"]), postmaster.ResultPending)
            and not postmaster.unpublished(send.STATE, reservation["entry_id"]))


# The other machine runs the same functions with its copy of the repository. If that copy does not have a function that they
# use, or does not have the row, the program ends with an error, and `start` refuses.
REMOTE_SCAN = f"""from __future__ import annotations
import json, sys
from contextlib import suppress
from datetime import datetime, timedelta
from enum import StrEnum
from scripts.message import postmaster, review_hold, send
from scripts.production import staff
{"\n".join(map(inspect.getsource, (SavedMail, list_files, scan_mail, scan_groups, scan_pause, scan_attempts, is_open)))}
state, (identity, *names) = review_hold.message_state_directory(), sys.argv[1:]
member = staff.local_snapshot().by_id(staff.StaffId(identity))
if member is None:
    raise LookupError(f"the staff record of this machine has no row {{identity}}. Its copy of the record can be old")
print(json.dumps({{"rows": [*scan_mail(state, identity, names, {ADDRESS_FIELDS})],
                  "files": [*scan_groups(member), *scan_pause(member), *scan_attempts(member, names)]}}))
"""


class TransferRefused(staff.StaffRefused):
    """The mailbox keeps its owner."""

    def __init__(self, member: staff.StaffRow, cause: str) -> None:
        super().__init__(f"{member.name} ({member.id}): {cause}")


class RowOwner(IntEnum):
    """The answer of one address of a saved row. The lowest answer of all addresses of the row is its owner."""

    THIS_MEMBER = 0
    ANOTHER = 1
    # The address has a complete ID, and no staff member has it now. It can be a former session of each member.
    NO_MEMBER = 2
    UNKNOWN = 3
    # The address of a relay names no recipient.
    NOT_NAMED = 4


class SavedMessage(NamedTuple):
    """One message in the old mailbox. send.py delivers a message without a step for a person."""

    form: SavedMail
    file: str = ""
    step: str = ""


class MessageWithoutMember(NamedTuple):
    """One message to an ID that no staff member has now. It stops no start, and the move does not change it."""

    file: str


@dataclass(frozen=True)
class OldMailbox:
    """The addresses that send.py uses for one member, with the names of the queue files."""

    member: staff.StaffRow
    addresses: frozenset[str]

    @classmethod
    def of(cls, member: staff.StaffRow) -> OldMailbox:
        session = member.current_session
        keys = (send.staff_queue_key(member.id), mailbox_guard.QUEUE_SESSION_PREFIX + session, CODEX_PREFIX + session)
        sockets = [SOCKET_PREFIX + record["messagingSocketPath"] for record in sessions.live_sessions()
                   if record["sessionId"] == session and record["messagingSocketPath"]]
        return cls(member, frozenset((*keys, *(send.queue_path(key).name for key in keys), member.id, member.name, session,
                                      SESSION_PREFIX + session, *sockets)))

    def saved_mail(self) -> list[SavedMessage | MessageWithoutMember]:
        """List the mail on this machine. The caller holds the locks of the old mailbox."""
        rows = scan_mail(send.STATE, self.member.id, [*self.addresses], (*ADDRESS_FIELDS, "from", "key"))
        files = (*scan_groups(self.member), *scan_pause(self.member), *scan_attempts(self.member, self.addresses))
        return [*self.messages(rows), *map(self.message_without_a_row, files)]

    def message_without_a_row(self, form: SavedMail) -> SavedMessage:
        """send.py delivers the file of a pause only after the resume."""
        is_paused = form is SavedMail.PAUSE and isinstance(self.member.paused, staff.Paused)
        return SavedMessage(form, step=_resume_step(self.member) if is_paused else "")

    def messages(self, rows: Iterable[FoundRow], host: str = "") -> Iterator[SavedMessage | MessageWithoutMember]:
        """Select the mail of the member and of no member from the rows of one machine. An empty host is this machine."""
        membership, records = staff.snapshot(), sessions.live_sessions()
        for path, is_named, fields in rows:
            folder, name = Path(path).parts[-2:]
            is_open_reply = folder == REPLIES and "stable_recipient" not in fields
            file = f"{path} on {host}" if host else path
            if folder == REQUESTS:
                yield SavedMessage(SavedMail.UNREAD_REQUEST, file)
                continue
            form = (SavedMail.UNRESOLVED_REPLY if folder == REPLIES else SavedMail.PEER if name.startswith(PEER_QUEUE)
                    else SavedMail.PARKED_PEER if name.startswith(PARKED_PEER_QUEUE) else SavedMail.QUEUED)
            if not fields:
                part = "it" if folder == REPLIES else "the damaged row"
                yield SavedMessage(form, file, f"{file} is damaged. A person must read it and remove {part}")
                continue
            owner = RowOwner.THIS_MEMBER if is_named or is_open_reply else self._row_owner(fields, host, membership, records)
            if owner is RowOwner.UNKNOWN:
                yield SavedMessage(form, file, f"The recipient of a message in {file} is not known. "
                                   + "A person must read it, send it again if it is necessary, and remove the row")
            elif owner is RowOwner.NO_MEMBER:
                yield MessageWithoutMember(file)
            elif owner is not RowOwner.THIS_MEMBER:
                continue
            elif is_open_reply and not is_named:
                target = _relay_member(send.as_str(fields.get("relay_sender")))
                if target is None:
                    yield SavedMessage(form, file, f"The staff member of the reply {file} is not known. send.py ends a reply after "
                                       + "15 minutes. If the file stays, a person must read it and remove it")
                elif target.id == self.member.id:
                    yield SavedMessage(form, file)
            elif fields.get("delivered_unconfirmed"):
                yield SavedMessage(SavedMail.UNCONFIRMED, file, _removal_step(file, fields, host))
            elif form is SavedMail.PEER and not fields.get("peer_host"):
                yield SavedMessage(form, file, f"No program delivers the message in {file}. "
                                   + "A person must read it, send it again and remove the row")
            else:
                yield SavedMessage(form, file)

    def _row_owner(self, fields: Mapping[str, object], host: str, membership: staff.StaffSnapshot,
                   records: list[sessions.SessionRecord]) -> RowOwner:
        """Find the member of a row whose addresses do not have the exact form of a name of this member."""
        answers = [RowOwner.NOT_NAMED]
        for field in (CLAUDE_RECIPIENT, "stable_recipient", "to"):
            address = send.as_str(fields.get(field))
            for prefix in (mailbox_guard.QUEUE_SESSION_PREFIX, review_hold.DIRECTOR_BATCH_PREFIX):
                if address.startswith(prefix):
                    address = SESSION_PREFIX + address.removeprefix(prefix)
            is_socket = address.startswith(SOCKET_PREFIX)
            # A socket of the other machine is not a socket of this member. Another prefix is a queue of send.py, as is an outbox.
            if (not address or address.startswith(STAFF_PREFIX + send.COURIER_OUTBOX)
                    or (host if is_socket else ":" in address and not address.startswith(NATIVE_PREFIXES))):
                continue
            target = send.resolve_staff_recipient(address, membership, records=records)
            if isinstance(target, staff.StaffRow):
                answers.append(RowOwner.THIS_MEMBER if target.id == self.member.id else RowOwner.ANOTHER)
            elif address.startswith(NATIVE_PREFIXES):
                answers.append(RowOwner.NO_MEMBER)
            elif address == USER or address in {SOCKET_PREFIX + record["messagingSocketPath"] for record in records}:
                answers.append(RowOwner.ANOTHER)
            else:
                answers.append(RowOwner.UNKNOWN)
        return min(answers)


def _relay_member(sender: str) -> staff.StaffRow | None:
    """Find the member of a reply from its relay sender, as the recovery of send.py does."""
    membership = staff.snapshot()
    target = (membership.by_id(staff.StaffId(sender)) or membership.by_current_session(sender)
              or send.resolve_staff_recipient(sender, membership))
    return target if isinstance(target, staff.StaffRow) else None


def _removal_step(file: str, fields: Mapping[str, object], host: str) -> str:
    """Tell how a person removes a message that can already be with the member."""
    by_hand = f"A person must read the message in {file} and remove the row"
    if host:
        return by_hand
    address = send.as_str(fields.get("stable_recipient")) or send.as_str(fields.get("to"))
    if address.startswith((CODEX_PREFIX, PEER_ADDRESS)):
        return f"No command removes the message for {address}. {by_hand}"
    key = send.as_str(fields.get("key"))
    command = shlex.join(["send.py", "retire", "--to", address, "--from", send.as_str(fields.get("from")), "--key", key or "none"])
    scope = "" if key else " (it removes each message of this sender without a key)"
    return f"Read the message in {file}, then run: {command}{scope}"


@contextmanager
def _transfer(name: str) -> Generator[staff.StaffRow]:
    """Resolve the lock by staff ID. Read the member again after the previous transfer ends."""
    identity = _member(name).id
    with file_lock.exclusive(staff.record_path().with_name(f"staff.courier.transfer-{identity}.lock")):
        yield _member(identity)


def start(name: str) -> str:
    """Give the mailbox to cargo-courier and return the result for the user."""
    with _transfer(name) as member:
        return _start(member)


def _start(member: staff.StaffRow) -> str:
    _require_transferable(member)
    is_owned = member.mailbox_owner is staff.MailboxOwner.CARGO_COURIER
    if not is_owned:
        _require_courier(member)
    # A request of this machine can go to the other machine and leave this one. Such a request must stop the start here,
    # before the search there. A later request needs a new session, and the check of the session below finds that.
    _ = _require_empty(member)
    if not is_owned:
        _require_active(member)
    on_peer = _require_empty_peer(member)
    _start_mailboxes(member)
    # Each sender takes the two locks in this order. The staff transaction takes its lock after them.
    with review_hold.pause_lock(member.id):
        checked, member = member, _member(member.id)
        if (member.current_session, member.mailbox_owner) != (checked.current_session, checked.mailbox_owner):
            raise TransferRefused(member, "the session or the mailbox owner changed during the check. Run the command again")
        if is_owned:
            # A person can write the field with mail in the old mailbox. An earlier start can also stop before the index
            # build and the wake. The staff writer completes them.
            with send.locked():
                without_member = [*_require_empty(member), *on_peer]
                _ = staff.set_mailbox_owner(member, staff.MailboxOwner.CARGO_COURIER)
            return f"{member.name} ({member.id}): cargo-courier already owns the mailbox{_mail_without_member(without_member)}"
        _require_transferable(member)
        _require_active(member)
        session = SessionInput(member)
        session.require_read()
        with send.locked():
            _require_no_move(member)
            _require_notice_reader(member)
            without_member = [*_require_empty(member), *on_peer]
            session.require_still_read()
            _ = staff.set_mailbox_owner(member, staff.MailboxOwner.CARGO_COURIER)
    return f"{member.name} ({member.id}): cargo-courier owns the mailbox{_mail_without_member(without_member)}"


def _start_mailboxes(member: staff.StaffRow) -> None:
    """Let the mailboxes in cargo-courier take mail. This removes the waiting messages of a stopped mailbox there."""
    record = staff.record_path()
    if _has_open_stop(member):
        raise TransferRefused(member, "an earlier rollback did not take all the mail out of cargo-courier. Run "
                              + f"`mailbox_transfer.py rollback {member.name} --take-mail` first")
    for mailbox in staff.courier_mailboxes(member):
        # The mailbox can get mail as soon as it starts, so a later stop must read it again. A start that fails here can give
        # a second copy after a rollback with --take-mail, but it hides no mail.
        courier_index.clear_stop(record, mailbox)
        try:
            courier_move.start_mailbox(mailbox)
        except OSError as error:
            raise TransferRefused(member, str(error)) from error


def _has_open_stop(member: staff.StaffRow) -> bool:
    return any(courier_index.read_stop(staff.record_path(), mailbox) is courier_index.MailboxStop.STOPPING
               for mailbox in _all_mailboxes(member))


def _mail_without_member(messages: list[MessageWithoutMember]) -> str:
    """Give one more line about old mail that can be for a former session. The staff record does not have those sessions."""
    if not messages:
        return ""
    files = ", ".join(dict.fromkeys(message.file for message in messages))
    return (f"\nMessages with an address that no staff member has now: {len(messages)}, in {files}. The move does not change them. "
            + "If one address is a former session of the member, a person must read them")


def rollback(name: str) -> str:
    """Give the mailbox back to send.py and return the result for the user."""
    with _transfer(name) as member:
        if _has_open_stop(member):
            return _take_back(member, needs_all=False)
        already = "already " if member.mailbox_owner is staff.MailboxOwner.SEND_PY else ""
        _ = staff.set_mailbox_owner(member, staff.MailboxOwner.SEND_PY)
        _ = review_hold.request_kept_delivery(member.id)
        return f"{member.name} ({member.id}): send.py {already}owns the mailbox\n{_mail_that_stays(member)}"


def take_back(name: str) -> str:
    with _transfer(name) as member:
        return _take_back(member, needs_all=True)


def _take_back(member: staff.StaffRow, *, needs_all: bool) -> str:
    """Take the waiting mail out of cargo-courier, give the mailbox back to send.py and return the result for the user.

    A run that stops at any line is complete after one more run. Without `needs_all`, the mail of a mailbox that cargo-courier
    cannot stop stays there, and send.py owns the mailbox of the member.
    """
    _require_local_machine(member)
    stopped = _stop_mailboxes(member)
    if stopped.faults and needs_all:
        step = (f". If this fault stays, `mailbox_transfer.py rollback {member.name}` gives the mailbox to send.py without this mail"
                if member.mailbox_owner is staff.MailboxOwner.CARGO_COURIER else "")
        raise TransferRefused(member, "; ".join(stopped.faults.values()) + step)
    _store(member, stopped)
    _ = review_hold.request_kept_delivery(member.id)
    counts = Counter(message.state for message in stopped.messages)
    text = ("send.py owns the mailbox\nMessages from cargo-courier: "
            + ", ".join(f"{state}: {counts[state]}" for state in courier_move.MessageState)
            + ". send.py delivers the waiting messages. Each uncertain or failed message gives one notice")
    if failed := [f"{uuid.UUID(message.id)} from {message.sender}" for message in stopped.messages
                  if message.state is courier_move.MessageState.FAILED]:
        text += f"\nNo program sends a failed message again: {', '.join(failed)}"
    if uncertain := [f"{uuid.UUID(message.id)} from {message.sender}" for message in stopped.messages
                     if message.state is courier_move.MessageState.UNCERTAIN]:
        text += f"\nThe member can have an uncertain message, and no program sends it again: {', '.join(uncertain)}"
    if stopped.faults:
        text += (f"\nMail can stay in cargo-courier, and no program delivers it: {'; '.join(stopped.faults.values())}. "
                 + "When cargo-courier works again, "
                 + f"`mailbox_transfer.py rollback {member.name} --take-mail` gives that mail to send.py")
    current = staff.courier_mailboxes(*staff.local_snapshot().rows)
    try:
        former = courier_index.waiting_conversations_without_owner(staff.record_path(), current)
    except OSError as error:
        former = set[str]()
        text += f"\nThe mailboxes of former conversations are not readable, so mail can also wait there: {error}"
    if former:
        text += (f"\nMail stays in cargo-courier in {', '.join(sorted(former))}. "
                 + "The owner of each of these conversations is unknown.")
    return f"{member.name} ({member.id}): {text}"


class StoppedMail(NamedTuple):
    """The result of one try to stop the mailboxes of a member."""

    # cargo-courier gave the complete list of each of these mailboxes.
    mailboxes: list[str]
    messages: list[courier_move.CourierMessage]
    # The text for each mailbox that cargo-courier did not stop. Its mark stays `stopping`.
    faults: dict[str, str]


def _all_mailboxes(member: staff.StaffRow) -> list[str]:
    """The mailboxes of the member, and those of a former conversation whose stop did not end."""
    return list(dict.fromkeys((*staff.courier_mailboxes(member), *courier_index.find_stopping(staff.record_path(), member.id))))


def _stop_mailboxes(member: staff.StaffRow) -> StoppedMail:
    """Stop each mailbox whose mail is not with send.py. The mark comes first, so a start waits for the end of the stop."""
    record, stopped, present = staff.record_path(), StoppedMail([], [], {}), staff.courier_mailboxes(member)
    for mailbox in _all_mailboxes(member):
        try:
            if courier_index.read_stop(record, mailbox) is courier_index.MailboxStop.TAKEN:
                continue
            # cargo-courier refuses a mailbox that does not exist and whose conversation is not in the staff record. The name
            # of a former conversation comes only from its mark. Such a mailbox has no mail, and no stop is necessary.
            if mailbox not in present and not courier_index.has_mailbox(mailbox):
                courier_index.clear_stop(record, mailbox)
                continue
            courier_index.save_stop(record, mailbox, courier_index.MailboxStop.STOPPING, member.id)
            stopped.messages.extend(courier_move.stop_mailbox(mailbox))
        except (OSError, conf.Unusable) as error:
            stopped.faults[mailbox] = f"{mailbox}: {error}"
        else:
            stopped.mailboxes.append(mailbox)
    for message in stopped.messages:
        if message.state in (courier_move.MessageState.UNCERTAIN, courier_move.MessageState.FAILED):
            send.report_courier_problem(member.id, message)
    return stopped


def _store(member: staff.StaffRow, stopped: StoppedMail) -> None:
    """Save the waiting messages in the old mailbox, and only then change its owner."""
    waiting = [message for message in stopped.messages if message.state is courier_move.MessageState.WAITING]
    with review_hold.pause_lock(member.id), send.locked():
        # A send can make the mailbox of a new conversation, and nothing stopped that one.
        current = _member(member.id)
        if current.mailbox_owner != member.mailbox_owner:
            raise TransferRefused(member, "the mailbox owner changed during the stop. Run the command again")
        if staff.courier_mailboxes(current) != staff.courier_mailboxes(member):
            raise TransferRefused(member, "the session changed during the stop. Run the command again")
        send.keep_courier_mail(member.id, waiting)
        for mailbox in stopped.mailboxes:
            courier_index.save_stop(staff.record_path(), mailbox, courier_index.MailboxStop.TAKEN, member.id)
        _ = staff.set_mailbox_owner(member, staff.MailboxOwner.SEND_PY)


def _mail_that_stays(member: staff.StaffRow) -> str:
    """Tell how a person finds the mail that cargo-courier still has. It has no command that lists waiting mail."""
    taken = courier_index.find_taken(staff.record_path())
    mailboxes = [name for name in staff.courier_mailboxes(member) if name not in taken]
    if not mailboxes:
        return "send.py has the mail that waited in cargo-courier, and delivers it"
    folders = " and ".join(str(courier_index.pending_folder(name)) for name in mailboxes)
    wakes = "; ".join(shlex.join(["cargo-courier", "wake", "--mailbox", name]) for name in mailboxes)
    return ("Mail that is already in cargo-courier stays there. cargo-courier delivers it when the member is active and the route is "
            + f"on. Each file in {folders} is one message without a confirmed delivery. It can also be a failed message. "
            + f"This command starts only the work that is due: {wakes}. "
            + f"If cargo-courier does not work, `mailbox_transfer.py rollback {member.name} --take-mail` gives that mail to send.py")


def _member(name: str) -> staff.StaffRow:
    if not staff.is_owner():
        raise staff.StaffRefused(f"{name}: this machine is not the staff authority {staff.OWNER_MACHINE}")
    member = staff.local_recipient(name)
    if isinstance(member, staff.UnresolvedStaffName):
        raise staff.StaffRefused(f"{name}: the staff name is {member.value}")
    return member


def _require_transferable(member: staff.StaffRow) -> None:
    if base_kind(member.kind) == "worker":
        raise TransferRefused(member, "the row is a worker")
    if isinstance(member.mailbox_owner, staff.UnknownMailboxOwner):
        raise TransferRefused(member, mailbox_guard.owner_fault(member.mailbox_owner))
    _require_local_machine(member)


def _require_local_machine(member: staff.StaffRow) -> None:
    machine = staff.member_machine(member)
    if not machine:
        raise TransferRefused(member, "the row names no machine")
    if not staff.same_worktree_host(machine, remote.local_machine()):
        raise TransferRefused(member, f"the member is on another machine: {machine}. Run the command on {machine}")


def _resume_step(member: staff.StaffRow) -> str:
    return f"Run `agents resume {member.name}` first"


def _require_active(member: staff.StaffRow) -> None:
    if isinstance(member.paused, staff.Paused):
        raise TransferRefused(member, f"the member is paused. {_resume_step(member)}")


def _require_courier(member: staff.StaffRow) -> None:
    try:
        _ = courier_index.find_courier()
    except courier_index.CourierAbsent as error:
        raise TransferRefused(member, str(error)) from error
    family = models_registry.member_family(member)
    if family == "assigned":
        raise TransferRefused(member, "the row does not show if the member runs Claude or Codex")
    route = f"courier.route.{family}"
    if conf.read("send").value(route, str, default=ROUTE_OFF) != ROUTE_ON:
        raise TransferRefused(member, f"the route is off: {route} in send.conf is not {ROUTE_ON}")


def _require_empty_peer(member: staff.StaffRow) -> list[MessageWithoutMember]:
    """Refuse mail for the member that waits on the other machine, and return the mail of no member there.

    The call only reads, and it holds no lock.
    """
    host, mailbox = remote.other_machine(), OldMailbox.of(member)
    names = sorted(address for address in mailbox.addresses if not address.startswith(SOCKET_PREFIX))
    command = f'"$HOME/.claude/scripts/lib/py" -c {shlex.join([REMOTE_SCAN, member.id, *names])}'
    try:
        code, output, errors = peer_reach.run(host, [command], lambda args: send.run(args, "", send.delivery_timeout()))
    except (OSError, subprocess.SubprocessError) as error:
        raise TransferRefused(member, f"{host} did not answer the check for saved mail: {error}") from error
    answer = send.as_dict(send.loads(output))
    if code != 0 or not {"rows", "files"} <= answer.keys():
        raise TransferRefused(member, f"{host} did not answer the check for saved mail: {errors or output}")
    rows = ((send.as_str(path), is_named is True, send.as_dict(fields))
            for path, is_named, fields in map(send.as_list, send.as_list(answer["rows"])))
    files = (mailbox.message_without_a_row(SavedMail(form)) for form in map(send.as_str, send.as_list(answer["files"])))
    return _refuse_mail(member, f"{host} has saved mail for the member", [*mailbox.messages(rows, host), *files])


def _require_no_move(member: staff.StaffRow) -> None:
    """The journal of an open account move can hold unread messages that go back to the old mailbox."""
    claims = moves.read_member_move_claims(member.id)
    request = claims.admitted.request if isinstance(claims.admitted, moves.MemberMoveClaim) else claims.pending
    if isinstance(request, moves.MemberMoveRequest):
        raise TransferRefused(member, stop_resume.open_move_refusal(member, request))


def _require_notice_reader(member: staff.StaffRow) -> None:
    """Keep one reader that does not need cargo-courier. The message lock makes a second start wait for this one."""
    record = staff.snapshot()
    others = replace(record, rows=tuple(row for row in record.rows if row.id != member.id and mailbox_guard.owns_old_mailbox(row)))
    try:
        _ = send.message_notice_holder(others)
    except staff.StaffRefused as error:
        raise TransferRefused(member, "after the transfer, no member with a mailbox in send.py can read the notices of failed "
                              + f"messages. Give the duty {staff.Duty.MESSAGE_OWNER_NOTICES} or {staff.Duty.UNROUTED_ALERTS} "
                              + "to a member whose mailbox stays with send.py") from error


def _require_empty(member: staff.StaffRow) -> list[MessageWithoutMember]:
    """Refuse mail for the member on this machine, and return the mail of no member."""
    try:
        saved = OldMailbox.of(member).saved_mail()
    except review_hold.BATCH_READ_ERRORS as error:
        raise TransferRefused(member, f"the old mailbox is not readable: {error}") from error
    return _refuse_mail(member, "the old mailbox is not empty", saved)


def _refuse_mail(member: staff.StaffRow, cause: str,
                 found: list[SavedMessage | MessageWithoutMember]) -> list[MessageWithoutMember]:
    """Refuse the saved mail of the member, and tell a person how to continue. Return the mail of no member."""
    saved = [message for message in found if isinstance(message, SavedMessage)]
    if not saved:
        return [message for message in found if isinstance(message, MessageWithoutMember)]
    forms = ", ".join(f"{form.value}: {count}" for form, count in Counter(message.form for message in saved).items())
    steps = list(dict.fromkeys(message.step for message in saved if message.step))
    waiting = [message.file for message in saved if not message.step]
    if waiting:
        files = ", ".join(dict.fromkeys(filter(None, waiting)))
        # send.py delivers nothing from the old mailbox of a transferred member.
        step = (f"Run `mailbox_transfer.py rollback {member.name}`, because send.py must deliver this mail"
                if member.mailbox_owner is staff.MailboxOwner.CARGO_COURIER else "send.py delivers this mail first")
        steps.insert(0, step + (f": {files}" if files else ""))
    raise TransferRefused(member, f"{cause} ({forms}). {'. '.join(steps)}")


class SessionInput:
    """The mail that send.py gave to the current session. After the transfer, no program recovers an unread message."""

    def __init__(self, member: staff.StaffRow) -> None:
        self._member: staff.StaffRow = member
        self._is_codex: bool = models_registry.member_family(member) == "codex"
        # The second search starts at the end of the first search.
        self._scans: dict[str, send.UnreadScan] = {}

    def require_read(self) -> None:
        """Search the complete input. The caller holds the pause lock, so few deliveries start after this search.

        A delivery of a kept message and an announcement without a key do not take that lock.
        """
        self.require_still_read()

    def require_still_read(self) -> None:
        """Search the part of the Claude transcript that is new since the last search, or the Codex queue again.

        The last search is under the message lock and after the check of the old mailbox. That check finds a delivery in
        progress by its row or its claim, and this search finds the message of a complete delivery.
        """
        if self._is_codex:
            self._require_codex_read()
            return
        session, owner = self._member.current_session, send.staff_queue_key(self._member.id)
        damage: list[str] = []
        try:
            search = send.scan_unread_peers(session, session, owner, damage, self._scans, send.saved_recovery(owner, session))
        except review_hold.BATCH_READ_ERRORS as error:
            raise TransferRefused(self._member, f"the transcript of the session is not readable: {error}") from error
        if damage:
            raise TransferRefused(self._member, f"the transcript can hold an unread message: {damage[0]}")
        self._refuse_unread(len(search.messages))

    def _require_codex_read(self) -> None:
        home = self._member.home
        if not isinstance(home, staff.SessionHome):
            raise TransferRefused(self._member, "the row does not name the account home of the Codex session")
        entries = switch_queue.read_source_queue(home.path, self._member.current_session)
        if isinstance(entries, switch_queue.QueueUnreadable):
            raise TransferRefused(self._member, f"the input of the Codex session is not readable: {entries.reason}")
        self._refuse_unread(len(entries))

    def _refuse_unread(self, count: int) -> None:
        if count:
            has_ended = isinstance(self._member.exited, staff.Exited) or not self._is_codex and isinstance(
                sessions.session_liveness(self._member.current_session), sessions.SessionNotLive)
            step = f"The session ended. {_resume_step(self._member)}. " if has_ended else ""
            raise TransferRefused(self._member, f"the session did not read all its mail (messages: {count}). "
                                  + f"{step}Start again after the session reads it")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, action in (("start", start), ("rollback", rollback)):
        words = commands.add_parser(command)
        _ = words.add_argument("member", metavar="MEMBER", help="staff name or staff ID")
        words.set_defaults(action=action)
    _ = words.add_argument("--take-mail", dest="action", action="store_const", const=take_back,
                           help="take the waiting mail out of a cargo-courier that does not work")
    arguments = parser.parse_args(argv)
    try:
        print(cast(Callable[[str], str], arguments.action)(cast(str, arguments.member)))
    except (OSError, ValueError, LookupError, staff.StaffRefused) as error:
        print(f"mailbox_transfer: {' '.join(str(error).split())}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
