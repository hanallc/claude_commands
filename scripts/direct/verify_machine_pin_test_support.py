"""Tests give verify.sh a producer's answer in place of the removed machine flags (List 2602).

verify.sh refuses --mac, --local and --target. A test that needs a pinned run writes the old flag in its
words; this module moves it into FIXTURE_MACHINE_PIN in the test's environment and gives the run its ask,
as --one-machine does. verify.sh asks the queue; the fixture queue answers with this value
(admission_test_support). verify.sh itself does not read FIXTURE_MACHINE_PIN.
A shell test that copies the parser functions adds FIXTURE_PIN_READER in place of the queue question.
"""
from __future__ import annotations

from collections.abc import Sequence

PIN_ENVIRONMENT = "FIXTURE_MACHINE_PIN"
# verify.sh sets it from --one-machine; a detached or pinned verify.sh of the same run reads it.
ASK_ENVIRONMENT = "VERIFY_ONE_MACHINE"
FIXTURE_PRODUCER = "fixture producer"
_MACHINES = {"--mac": "mac", "--local": "natedev"}
# The verify.sh functions that a shell test copies to read routing words and the run's pin.
PARSER_FUNCTIONS = ("verify_option_takes_value", "check_gpu_test_pin", "apply_machine_pin",
                    "parse_routing_arguments")
# A shell test's answer in place of the queue question: the pin that the test set.
FIXTURE_PIN_READER = f'\nMACHINE_PIN=${{{PIN_ENVIRONMENT}-}}\n'
# The refusal of --env or --fetch in a run that no producer allowed the Mac.
ENV_NEEDS_MAC_PIN = "--env and --fetch need a run that a producer allowed the Mac (--one-machine \"<reason>\")."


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
    return tuple(kept), {PIN_ENVIRONMENT: pin, ASK_ENVIRONMENT: "fixture reason" if pin else ""}


def pinned_command(words: Sequence[str]) -> tuple[str, ...]:
    """A command that runs the words with the pin of their old machine flag set by env."""
    kept, pin = machine_pin(words)
    return ("env", *(f"{name}={value}" for name, value in pin.items()), *kept)
