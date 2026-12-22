"""A run that nate authorized outside daily_limit_usd (List 930).

The monthly limit counts each run. Only the daily count leaves out a run outside the daily limit.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

# The gate.py flag that takes nate's words for a run.
OUTSIDE_DAILY_LIMIT_FLAG = '--outside-daily-limit'
# The saved key of a run that nate put outside daily_limit_usd (List 930); its value is his words.
OUTSIDE_DAILY_LIMIT = 'outside_daily_limit'


@dataclass(frozen=True)
class CountedInDailyLimit:
    """The run counts toward daily_limit_usd."""


@dataclass(frozen=True)
class OutsideDailyLimit:
    """nate authorized the run outside daily_limit_usd; monthly_limit_usd still counts it."""
    words: str


COUNTED_IN_DAILY_LIMIT = CountedInDailyLimit()
DailyLimitScope = CountedInDailyLimit | OutsideDailyLimit


def daily_limit_scope(words: str) -> DailyLimitScope:
    """Read the saved words of a run; a run with no words counts toward the daily limit."""
    text = ' '.join(words.split())
    return OutsideDailyLimit(text) if text else COUNTED_IN_DAILY_LIMIT


def command_daily_limit(command: Sequence[str]) -> DailyLimitScope:
    """Read the daily limit scope of a run from its gate command words."""
    for index, word in enumerate(command):
        if word == OUTSIDE_DAILY_LIMIT_FLAG and index + 1 < len(command):
            return daily_limit_scope(command[index + 1])
        if word.startswith(OUTSIDE_DAILY_LIMIT_FLAG + '='):
            return daily_limit_scope(word.removeprefix(OUTSIDE_DAILY_LIMIT_FLAG + '='))
    return COUNTED_IN_DAILY_LIMIT
