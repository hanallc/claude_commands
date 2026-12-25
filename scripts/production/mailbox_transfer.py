"""Move the mailbox of one staff member between send.py and cargo-courier.

start MEMBER     give the mailbox to cargo-courier, if the old mailbox is empty
rollback MEMBER  give the mailbox back to send.py

MEMBER is a staff name or a staff ID. Each command is safe to run again.
Before the first start, each send.py release worker, each detached_runs.py program and each detached account move of
stop_resume.py that loaded send.py without mailbox_guard.py must end. Such a program can still write to the old mailbox.
After a rollback, the mail in the mailbox of cargo-courier stays there, and the timers of cargo-courier deliver it.
"""
from __future__ import annotations

import argparse
import inspect
import shlex
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple, cast

from scripts.accounts import moves
from scripts.agents import remote, stop_resume
from scripts.lib import conf, models_registry, peer_reach
from scripts.message import mailbox_guard, postmaster, review_hold, send, sessions, switch_queue
from scripts.message.address import CODEX_PREFIX, SESSION_PREFIX, SOCKET_PREFIX, STAFF_PREFIX
from scripts.production import courier_index, staff
from scripts.production.development_roles import base_kind

ROUTE_ON = "on"
ROUTE_OFF = "off"
PEER_ADDRESS = "peer:"
PEER_QUEUE = send.file_name(PEER_ADDRESS)
PARKED_PEER_QUEUE = send.file_name("parked-peer:")
REPLIES = "unresolved-replies"
REQUESTS = "releases"
# The answer of the other machine has only these fields. It never has the text of a message.
ADDRESS_FIELDS = ("to", "stable_recipient", "relay_sender", "peer_host", "delivered_unconfirmed")
# The file, the result of the search for the names of the member, and the selected fields. A damaged row has no fields.
FoundRow = tuple[str, bool, dict[str, object]]


def scan_mail(state: Path, identity: str, names: Sequence[str], fields: Sequence[str]) -> Iterator[FoundRow]:
    """Find each saved row and request with a name of the member, and each reply without a recipient. Change nothing.

    The other machine runs the source of this function, so it uses only parts that an older copy of the repository has.
    """
    # The release worker saves the recovered mail before it removes the request, so the requests come first.
    for path in sorted((state / "releases").glob("*.json")):
        with suppress(FileNotFoundError):
            text = path.read_text(encoding="utf-8", errors="replace")
            request = send.as_list(send.loads(text))
            if request[1:3] == [identity, "--unread"] or not request and identity in text:
                yield str(path), True, {}
    for folder in ("queue", "unresolved-replies"):
        for path in sorted((state / folder).glob("*.jsonl")):
            for line in filter(str.strip, path.read_text(encoding="utf-8", errors="replace").split("\n")):
                # send.py writes only ASCII. A replacement character shows damage, also in a row that is still JSON.
                row = send.as_dict(None if "\N{REPLACEMENT CHARACTER}" in line else send.loads(line))
                row = send.as_dict(row.get("run_result_v1") or row.get("receipt_message")) or row
                found = {field: row[field] for field in fields if field in row}
                saved = send.as_dict(row.get("claude_recipient"))
                addresses = (path.name, row.get("to"), row.get("stable_recipient"), saved.get("conversation"),
                             saved.get("staff_id"), f"uds:{send.as_dict(saved.get('generation')).get('socket')}")
                # A damaged row can still be mail for this member.
                is_named = any(address in names for address in addresses) or not found and any(name in line for name in names)
                is_open_reply = folder == "unresolved-replies" and "stable_recipient" not in row
                if is_open_reply and found and "relay_sender" not in row:
                    # Only the machine of the reply has the record of its relay process.
                    found["relay_sender"] = send.relay_sender(send.as_str(row.get("to")))
                if is_named or is_open_reply:
                    yield str(path), is_named, found


REMOTE_SCAN = f"""from __future__ import annotations
import json, sys
from contextlib import suppress
from scripts.message import review_hold, send
{inspect.getsource(scan_mail)}
state, (identity, *names) = review_hold.message_state_directory(), sys.argv[1:]
print(json.dumps({{"rows": [*scan_mail(state, identity, names, {ADDRESS_FIELDS})]}}))
"""


class TransferRefused(staff.StaffRefused):
    """The mailbox keeps its owner."""

    def __init__(self, member: staff.StaffRow, cause: str) -> None:
        super().__init__(f"{member.name} ({member.id}): {cause}")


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


class SavedMessage(NamedTuple):
    """One message in the old mailbox. send.py delivers a message without a step for a person."""

    form: SavedMail
    file: str = ""
    step: str = ""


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

    def saved_mail(self) -> list[SavedMessage]:
        """List the mail on this machine. The caller holds the locks of the old mailbox."""
        rows = scan_mail(send.STATE, self.member.id, [*self.addresses], (*ADDRESS_FIELDS, "from", "key"))
        return [*self.messages(rows), *map(SavedMessage, (*self._groups(), *self._pause(), *self._attempts()))]

    def messages(self, rows: Iterable[FoundRow], host: str = "") -> Iterator[SavedMessage]:
        """Select the mail of the member from the rows of one machine. An empty host is this machine."""
        for path, is_named, fields in rows:
            folder, name = Path(path).parts[-2:]
            file = f"{path} on {host}" if host else path
            if folder == REQUESTS:
                yield SavedMessage(SavedMail.UNREAD_REQUEST, file)
                continue
            form = (SavedMail.UNRESOLVED_REPLY if folder == REPLIES else SavedMail.PEER if name.startswith(PEER_QUEUE)
                    else SavedMail.PARKED_PEER if name.startswith(PARKED_PEER_QUEUE) else SavedMail.QUEUED)
            if not fields:
                part = "it" if folder == REPLIES else "the damaged row"
                yield SavedMessage(form, file, f"{file} is damaged. A person must read it and remove {part}")
            elif not is_named:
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

    def _groups(self) -> Iterator[SavedMail]:
        identity, session = self.member.id, self.member.current_session
        directors = review_hold.scan_director_batches()
        directors.require_complete()
        keys = {review_hold.BatchRecipientKey(identity), review_hold.BatchRecipientKey(session),
                *map(review_hold.BatchRecipientKey.director, (session, *directors.conversations_for(identity, session))),
                *review_hold.staff_legacy_review_keys(identity, session)}
        for key in keys:
            if review_hold.reservation_snapshot(key).saved:
                yield SavedMail.GROUP

    def _pause(self) -> Iterator[SavedMail]:
        files = {review_hold.PauseFiles(self.member.id, "").path}
        pause = review_hold.director_pause(self.member, directory=send.STATE)
        if isinstance(pause, review_hold.DirectorPauseHold):
            # An older pause file has the name of its resume key.
            files.add(pause.sealed_path.with_suffix("").with_suffix(".held.md"))
            if not isinstance(pause.stage, review_hold.PausedDirector):
                yield SavedMail.RESUME
        for path in files:
            if path.exists():
                yield SavedMail.PAUSE

    def _attempts(self) -> Iterator[SavedMail]:
        for state in send.read_key_states(require_readable=True).values():
            for recipient, attempt in send.pending_deliveries(state, include_failed=False).items():
                addresses = {recipient, attempt.get("codex_pane_logical_recipient", ""),
                             *_mailbox_addresses(attempt.get("recipient"))}
                if not self.addresses.isdisjoint(addresses) and _is_open(attempt):
                    yield SavedMail.RESERVATION if "postmaster" in attempt else SavedMail.CLAIM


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


def _mailbox_addresses(saved: object) -> set[str]:
    """Return the addresses of a saved Claude recipient."""
    mailbox = send.as_dict(saved)
    parts = ((SESSION_PREFIX, mailbox.get("conversation")), (STAFF_PREFIX, mailbox.get("staff_id")),
             (SOCKET_PREFIX, send.as_dict(mailbox.get("generation")).get("socket")))
    return {prefix + value for prefix, part in parts if (value := send.as_str(part))}


def _is_open(attempt: send.PendingDelivery) -> bool:
    """An attempt is open until its time limit, or while the postmaster has its entry and no result."""
    reservation = attempt.get("postmaster")
    if reservation is not None and reservation["stage"] == "resolved":
        return False
    if send.now() - datetime.fromisoformat(attempt["started"]) < timedelta(seconds=attempt["limit_seconds"]):
        return True
    return (reservation is not None and reservation["stage"] == "publishing"
            and isinstance(postmaster.receipt(send.STATE, reservation["entry_id"]), postmaster.ResultPending)
            and not postmaster.unpublished(send.STATE, reservation["entry_id"]))


def start(name: str) -> str:
    """Give the mailbox to cargo-courier and return the result for the user."""
    member = _member(name)
    _require_transferable(member)
    if member.mailbox_owner is staff.MailboxOwner.CARGO_COURIER:
        # An earlier start can stop before the index build and the wake. The staff writer completes them.
        _ = staff.set_mailbox_owner(member, staff.MailboxOwner.CARGO_COURIER)
        return f"{member.name} ({member.id}): cargo-courier already owns the mailbox"
    _require_courier(member)
    _require_empty_peer(member)
    # Each sender takes the two locks in this order. The staff transaction takes its lock after them.
    with review_hold.pause_lock(member.id):
        member = _member(member.id)
        _require_transferable(member)
        session = SessionInput(member)
        session.require_read()
        with send.locked():
            _require_no_move(member)
            _require_notice_reader(member)
            _require_empty(member)
            session.require_still_read()
            _ = staff.set_mailbox_owner(member, staff.MailboxOwner.CARGO_COURIER)
    return f"{member.name} ({member.id}): cargo-courier owns the mailbox"


def rollback(name: str) -> str:
    """Give the mailbox back to send.py and return the result for the user."""
    member = _member(name)
    already = "already " if member.mailbox_owner is staff.MailboxOwner.SEND_PY else ""
    _ = staff.set_mailbox_owner(member, staff.MailboxOwner.SEND_PY)
    return f"{member.name} ({member.id}): send.py {already}owns the mailbox"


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
    machine = staff.member_machine(member)
    if not machine:
        raise TransferRefused(member, "the row names no machine")
    if not staff.same_worktree_host(machine, remote.local_machine()):
        raise TransferRefused(member, f"the member is on another machine: {machine}")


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


def _require_empty_peer(member: staff.StaffRow) -> None:
    """Refuse mail for the member that waits on the other machine. The call only reads, and it holds no lock."""
    host, mailbox = remote.other_machine(), OldMailbox.of(member)
    names = sorted(address for address in mailbox.addresses if not address.startswith(SOCKET_PREFIX))
    command = f'"$HOME/.claude/scripts/lib/py" -c {shlex.join([REMOTE_SCAN, member.id, *names])}'
    try:
        code, output, errors = peer_reach.run(host, [command], lambda args: send.run(args, "", send.delivery_timeout()))
    except (OSError, subprocess.SubprocessError) as error:
        raise TransferRefused(member, f"{host} did not answer the check for saved mail: {error}") from error
    answer = send.as_dict(send.loads(output)).get("rows")
    if code != 0 or answer is None:
        raise TransferRefused(member, f"{host} did not answer the check for saved mail: {errors or output}")
    rows = ((send.as_str(path), is_named is True, send.as_dict(fields))
            for path, is_named, fields in map(send.as_list, send.as_list(answer)))
    _refuse_mail(member, f"{host} has saved mail for the member", [*mailbox.messages(rows, host)])


def _require_no_move(member: staff.StaffRow) -> None:
    """The journal of an open account move can hold unread messages that go back to the old mailbox."""
    claims = moves.read_member_move_claims(member.id)
    request = claims.admitted.request if isinstance(claims.admitted, moves.MemberMoveClaim) else claims.pending
    if isinstance(request, moves.MemberMoveRequest):
        raise TransferRefused(member, stop_resume.open_move_refusal(member, request))


def _require_notice_reader(member: staff.StaffRow) -> None:
    """Keep one reader for the failed messages of send.py. The message lock makes a second start wait for this one."""
    record = staff.snapshot()
    others = replace(record, rows=tuple(row for row in record.rows if row.id != member.id))
    try:
        _ = send.message_notice_holder(others)
    except staff.StaffRefused as error:
        raise TransferRefused(member, "after the transfer, no member with a mailbox in send.py can read the notices of failed "
                              + f"messages. Give the duty {staff.Duty.MESSAGE_OWNER_NOTICES} or {staff.Duty.UNROUTED_ALERTS} "
                              + "to a member whose mailbox stays with send.py") from error


def _require_empty(member: staff.StaffRow) -> None:
    try:
        saved = OldMailbox.of(member).saved_mail()
    except review_hold.BATCH_READ_ERRORS as error:
        raise TransferRefused(member, f"the old mailbox is not readable: {error}") from error
    _refuse_mail(member, "the old mailbox is not empty", saved)


def _refuse_mail(member: staff.StaffRow, cause: str, saved: list[SavedMessage]) -> None:
    """Refuse the saved mail, and tell a person how to continue."""
    if not saved:
        return
    forms = ", ".join(f"{form.value}: {count}" for form, count in Counter(message.form for message in saved).items())
    steps = list(dict.fromkeys(message.step for message in saved if message.step))
    waiting = [message.file for message in saved if not message.step]
    if waiting:
        files = ", ".join(dict.fromkeys(filter(None, waiting)))
        steps.insert(0, "send.py delivers this mail first" + (f": {files}" if files else ""))
    raise TransferRefused(member, f"{cause} ({forms}). {'. '.join(steps)}")


class SessionInput:
    """The mail that send.py gave to the current session. After the transfer, no program recovers an unread message."""

    def __init__(self, member: staff.StaffRow) -> None:
        self._member: staff.StaffRow = member
        self._is_codex: bool = models_registry.member_family(member) == "codex"
        # The second search starts at the end of the first search.
        self._scans: dict[str, send.UnreadScan] = {}

    def require_read(self) -> None:
        """Search the complete input. The caller holds the pause lock, so no sender starts a new delivery."""
        if self._is_codex:
            self._require_codex_read()
        else:
            self.require_still_read()

    def require_still_read(self) -> None:
        """Search the part of the Claude transcript that is new since the last search."""
        if self._is_codex:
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
            raise TransferRefused(self._member, f"the session did not read all its mail (messages: {count}). "
                                  + "Start again after the session reads it")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = {"start": start, "rollback": rollback}
    _ = parser.add_argument("command", choices=commands)
    _ = parser.add_argument("member", metavar="MEMBER", help="staff name or staff ID")
    arguments = cast(Mapping[str, str], vars(parser.parse_args(argv)))
    try:
        print(commands[arguments["command"]](arguments["member"]))
    except (OSError, ValueError, LookupError, staff.StaffRefused) as error:
        print(f"mailbox_transfer: {' '.join(str(error).split())}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
