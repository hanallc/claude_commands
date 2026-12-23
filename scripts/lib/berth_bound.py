"""Name the environment that binds a process's edits to its unit's berth run, without the heavy berth imports."""
from __future__ import annotations

import os

from scripts.herdr.pane_env import BERTH_SESSION_ENV

BOUND_PHASE_ENVIRONMENT = "UNIT_BERTH_BOUND"
# Codex ends the shell hook after this time. The hook ends its own steps a little earlier, so its answer arrives.
SHELL_HOOK_SECONDS = 30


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
