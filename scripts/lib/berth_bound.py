"""Name the environment that binds a process's edits to its unit's berth run, without the heavy berth imports."""
from __future__ import annotations

import os

from scripts.herdr.pane_env import BERTH_SESSION_ENV

BOUND_PHASE_ENVIRONMENT = "UNIT_BERTH_BOUND"
# Codex ends each berth hook after this time.
BERTH_HOOK_SECONDS = 30
# The time that stays for the last answer before the caller ends the hook.
ANSWER_SECONDS = 5
# The part of ANSWER_SECONDS in which the shell hook can clear its record of the checked paths.
CLEAR_SECONDS = 2
# The time that the edit hook has for its own steps in Claude. Claude waits much longer, so a slow check can finish.
CLAUDE_EDIT_SECONDS = 90


def limit_seconds() -> float:
    """Return the time that a berth hook has for its own steps in Codex. It ends them early, so its answer arrives."""
    return BERTH_HOOK_SECONDS - ANSWER_SECONDS


def edits_for_a_unit() -> bool:
    """Read whether this process edits for a unit: a director, a unit's worker pane or a bound role.

    A worker pane has no `CLAUDE_CODE_SESSION_ID` (the pane launch removes it), but the launch gives it its
    berth work name in `CARGO_BERTH_SESSION_ID`. A director on Codex has `STAFF_ID` from each launch after its first one.
    At the first start of a new member there is no staff row, so that process has no `STAFF_ID`.
    """
    return bool(os.environ.get("CLAUDE_CODE_SESSION_ID")
                or os.environ.get("STAFF_ID")
                or os.environ.get(BERTH_SESSION_ENV)
                or os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1")
