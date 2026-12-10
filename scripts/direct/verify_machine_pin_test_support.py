"""Tests give verify.sh a producer's machine permission in place of the removed flags (List 2602).

verify.sh refuses --mac, --local and --target. A test that needs a pinned run writes the old flag in its
words; this module moves it into VERIFY_MACHINE_PIN, the answer that verify.sh reads from the queue.
An empty VERIFY_MACHINE_PIN keeps a test from asking the live queue.
"""
from __future__ import annotations

from collections.abc import Sequence

PIN_ENVIRONMENT = "VERIFY_MACHINE_PIN"
FIXTURE_PRODUCER = "fixture producer"
_MACHINES = {"--mac": "mac", "--local": "natedev"}


def machine_pin(words: Sequence[str]) -> tuple[tuple[str, ...], dict[str, str]]:
    """The verify words without the old machine flag, and the environment that pins the run as the flag did."""
    kept: list[str] = []
    pin = ""
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("--mac", "--local", "--target") and index + 1 < len(words) and not pin:
            value = words[index + 1]
            machine, reason = (value, "") if word == "--target" else (_MACHINES[word], value)
            pin = f"{machine}\t{FIXTURE_PRODUCER}\t{reason}"
            index += 2
            continue
        kept.append(word)
        index += 1
    return tuple(kept), {PIN_ENVIRONMENT: pin}
