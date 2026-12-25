"""Refuse a send and report the fault. `session_send` starts this program by its path."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys

from scripts.message.session_send import Refusal


def _refuse(refusal: Refusal, member: str, reason: str) -> None:
    """Refuse the send, and report the fault. No fault in the notice changes the exit code of a refusal."""
    print(f"REFUSED: {reason}", flush=True)
    try:
        # The refusal is already on stdout. A failed import here is a failed notice, and the refusal keeps its exit code.
        from scripts.message import send

        send.queue_refusal_notice(refusal, member, reason, program="session_send.py", outcome="refused")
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
