"""Fill push text examples with the name of the sample agent (List 3021).

The catalog stores the marker push_texts.SAMPLE_AGENT, not an agent name. Code that shows an example to nate
puts in the current name of the showrunner that holds the duty sample-alert-message-agent.
The review command puts in a made-up name, because it saves quotes of the examples (List 6139).
"""
from __future__ import annotations

import re

from scripts.notify.push_texts import SAMPLE_AGENT, PushExample
from scripts.production import staff

DUTY = staff.Duty.SAMPLE_ALERT_MESSAGE_AGENT
MADE_UP_NAME = "kestrel"
MARKER = re.compile(rf"(?<![\w-]){re.escape(SAMPLE_AGENT)}(?!\w)")


class SampleAgentMissing(ValueError):
    """No current showrunner holds the sample duty."""


def missing_text() -> str:
    return f"No showrunner holds {DUTY}, so the examples have no agent name. Run: agents duty move {DUTY} --to <showrunner>"


def sample_name(record: staff.StaffSnapshot | None = None) -> str:
    """Give the current name of the showrunner that holds the sample duty."""
    try:
        holder = staff.duty_holder(staff.snapshot() if record is None else record, DUTY)
    except staff.StaffRefused as error:
        raise SampleAgentMissing(str(error)) from error
    if isinstance(holder, staff.NoDutyHolder):
        raise SampleAgentMissing(missing_text())
    return holder.name


def fill(values: dict[str, str], name: str) -> dict[str, str]:
    return {key: MARKER.sub(name, value) for key, value in values.items()}


def review_values(example: PushExample) -> dict[str, str]:
    """Give the example values with a made-up name in place of each marker, so a saved quote names no session."""
    return fill(example.values, MADE_UP_NAME)


def example_values(example: PushExample, record: staff.StaffSnapshot | None = None) -> dict[str, str]:
    """Give the example values with the sample agent name in place of each marker."""
    if not any(MARKER.search(value) for value in example.values.values()):
        return dict(example.values)
    return fill(example.values, sample_name(record))
