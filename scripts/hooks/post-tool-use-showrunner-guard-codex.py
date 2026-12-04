#!/usr/bin/env python3
"""Report the changes observed during a Codex tool call."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys
from typing import TYPE_CHECKING

from scripts.hooks.showrunner_guard_deadline import CODEX_TOOLS, GuardMembership, probe_codex_enrollment

if TYPE_CHECKING:
    from scripts.hooks.showrunner_guard import Resolver


def main(*, resolver: Resolver | None = None) -> int:
    raw = sys.stdin.read()
    probe = probe_codex_enrollment(raw, check_legacy=resolver is None)
    if probe is not None and probe.member is GuardMembership.UNENROLLED:
        return 0

    from scripts.hooks.showrunner_guard import post_tool_front, resolve_production_paths

    return post_tool_front(raw, resolver=resolver or resolve_production_paths, tools=CODEX_TOOLS,
                           check_local_enrollment=True, probe=probe)


if __name__ == "__main__":
    raise SystemExit(main())
