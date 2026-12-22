"""Share status evidence between Accounts and the fault watch without an import cycle."""

from __future__ import annotations

from datetime import datetime
from enum import Enum, auto


class UsageAlertRule(Enum):
    HOLD_ONLY = auto()
    READ_IN_PROGRESS = auto()


# A completed failure supplies its attempt time.
UsageFailure = datetime | UsageAlertRule


class StatusNote(str):
    """A rendered note with its login state mark."""

    login_state_unknown: bool
    usage_failure: UsageFailure

    def __new__(cls, text: str, *, login_state_unknown: bool,
                usage_failure: UsageFailure = UsageAlertRule.HOLD_ONLY) -> StatusNote:
        note = super().__new__(cls, text)
        note.login_state_unknown = login_state_unknown
        note.usage_failure = usage_failure
        return note
