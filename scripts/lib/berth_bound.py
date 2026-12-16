"""Name the environment that binds a process's edits to its unit's berth run, without the heavy berth imports."""
from __future__ import annotations

import os

BOUND_PHASE_ENVIRONMENT = "UNIT_BERTH_BOUND"


def edits_for_a_unit() -> bool:
    """Read whether this process edits for a unit: a director's worker, a bound role or a held design."""
    return bool(os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("HELD_DESIGN_ID")
                or os.environ.get(BOUND_PHASE_ENVIRONMENT) == "1")
