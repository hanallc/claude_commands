"""The send program and the phone alert program of a sealed copy.

The box shows this file at the place of `message/send.py` and of `notify/pushover.py`.
A run of the program writes its request to the outbox and changes nothing else.
An import gets the real module, so the constants and the read functions stay the same.
A send from that real module finds no socket and no network in the box, and fails.
"""
from __future__ import annotations

import select
import sys
from pathlib import Path

HERE = Path(__file__)
REAL = Path("/sealed/code") / Path(*HERE.parts[-3:])
# A proof writes one outcome line of the send program here, for example "failed 3", to see a failed send.
SEND_OUTCOME = Path("/sealed/work/send-outcome")


def _text() -> str:
    """Read the message text when the caller gives it on standard input."""
    if sys.stdin is None or sys.stdin.isatty() or not select.select([sys.stdin], [], [], 0.2)[0]:
        return ""
    return sys.stdin.read()


def _main() -> int:
    sys.path.insert(0, "/sealed/stand_ins")
    import outbox  # pyright: ignore[reportImplicitRelativeImport]

    program, arguments = HERE.stem, sys.argv[1:]
    outcome, code = "sent", 0
    if program == "send" and SEND_OUTCOME.exists():
        word, _, number = SEND_OUTCOME.read_text(encoding="utf-8").strip().partition(" ")
        outcome, code = word, int(number)
    answer = f"{outcome.upper()}: outbox of the sealed copy" if program == "send" else "pushover: sent"
    outbox.write(program, arguments, _text(), answer)
    print(answer)
    return code


if __name__ == "__main__":
    raise SystemExit(_main())
exec(compile(REAL.read_bytes(), str(HERE), "exec"), globals())
