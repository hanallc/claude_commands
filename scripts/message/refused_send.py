"""Refuse a send and report the fault. `session_send` starts this program by its path."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from datetime import UTC, datetime
from hashlib import sha256
import sys
import time

from scripts.message.session_send import Refusal


def _report_refusal(refusal: Refusal, member: str, reason: str) -> None:
    """Tell the holder of the message notices about a refused send. The sender cannot correct the fault.

    Each wrong mailbox value gives one notice. A missing program gives one notice for each machine, program name and
    day (UTC), for all members together. Thus a later loss of the same program gives a new notice.
    """
    # The refusal is already on stdout. A failed import here is a failed notice, and the refusal keeps its exit code.
    from scripts.lib import machines
    from scripts.message import send
    from scripts.production import courier_index, staff

    match refusal:
        case Refusal.UNKNOWN_MAILBOX:
            key = f"missing-recipient:owner:mailbox:{sha256(reason.encode()).hexdigest()}"
            advice = "Each send to this member is refused. Correct the mailbox field of its staff row."
        case Refusal.MISSING_PROGRAM:
            machine, program = machines.this_machine(), courier_index.courier_program()
            day = datetime.fromtimestamp(time.time(), UTC).date().isoformat()
            key = f"missing-recipient:owner:courier-program:{machine}:{sha256(program.encode()).hexdigest()}:{day}"
            advice = (f"Sends from {machine} to members whose mailbox belongs to cargo-courier are refused. "
                      + f"Install cargo-courier on {machine}, or correct courier.program in send.conf.")
    target = f"staff:{member}"
    if send.once_accepted(key):
        return
    record = staff.snapshot()
    reader, _role = send.notice_reader(record, target)
    _ = send.queue_reader_notice(reader, record, key, target, "session_send.py", f"REFUSED: {reason}.", advice)


def _refuse(refusal: Refusal, member: str, reason: str) -> None:
    """Refuse the send, and report the fault. No fault in the notice changes the exit code of a refusal."""
    print(f"REFUSED: {reason}", flush=True)
    try:
        _report_refusal(refusal, member, reason)
    except Exception as error:
        print(f"session_send: no notice about {member}: {error}", file=sys.stderr)
    raise SystemExit(2)


def main() -> None:
    """Refuse the send that the arguments name: the cause, the staff id of the recipient and the reason."""
    arguments = sys.argv[1:]
    if len(arguments) != 3 or arguments[0] not in Refusal:
        raise SystemExit("usage: refused_send {--refuse-unknown-mailbox|--refuse-missing-program} MEMBER REASON")
    _refuse(Refusal(arguments[0]), arguments[1], arguments[2])


if __name__ == "__main__":
    main()
