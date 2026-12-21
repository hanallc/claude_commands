"""The Alerts page switches: each sender asks allowed(number) before it sends its alert."""
from __future__ import annotations

import sys

from scripts.lib import conf

FILE = "alerts"
KEY = "off"
# The value when no alert is switched off: a conf value cannot be empty.
NONE = "none"
SWITCHED_OFF_EXIT = 3


def switched_off() -> frozenset[int] | None:
    """The numbers switched off, or None when the setting cannot be read."""
    try:
        # A missing file or key switches nothing off. A sender then writes no warning and starts no Git recovery.
        if not conf.path(FILE).is_file():
            return None
        value = conf.read(FILE).value(KEY, str, default=NONE)
        return frozenset() if value == NONE else frozenset(int(word) for word in value.split())
    except (conf.Unusable, KeyError, OSError, ValueError):
        return None


def allowed(number: int) -> bool:
    """True unless the page switched the alert off. A read fault never silences an alert."""
    off = switched_off()
    return off is None or number not in off


def changed(off: frozenset[int], number: int, on: bool) -> str:
    """The setting value after one switch changes."""
    numbers = off - {number} if on else off | {number}
    return " ".join(str(value) for value in sorted(numbers)) or NONE


def main(arguments: list[str]) -> int:
    """`allowed N` returns 0 when alert N may send and SWITCHED_OFF_EXIT when it is off.

    Python can exit with status 1 on an uncaught error. Only SWITCHED_OFF_EXIT means Off.
    """
    if len(arguments) != 2 or arguments[0] != "allowed" or not arguments[1].isdigit():
        print("usage: switch.py allowed <alert number>", file=sys.stderr)
        return 2
    return 0 if allowed(int(arguments[1])) else SWITCHED_OFF_EXIT


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
