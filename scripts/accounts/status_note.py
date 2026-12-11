"""A rendered Accounts status note with its login state mark.

This module imports nothing, so accounts.py and account_faults.py can share the type without an import cycle.
"""

from __future__ import annotations


class StatusNote(str):
    """A rendered note with its login state mark."""

    login_state_unknown: bool

    def __new__(cls, text: str, *, login_state_unknown: bool) -> StatusNote:
        note = super().__new__(cls, text)
        note.login_state_unknown = login_state_unknown
        return note
