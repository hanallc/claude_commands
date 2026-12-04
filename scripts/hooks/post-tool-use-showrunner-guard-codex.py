#!/usr/bin/env python3
"""Report the changes observed during a Codex tool call."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys

from scripts.hooks.showrunner_guard import CODEX_TOOLS, Resolver, post_tool_front, resolve_production_paths


def main(*, resolver: Resolver = resolve_production_paths) -> int:
    return post_tool_front(sys.stdin.read(), resolver=resolver, tools=CODEX_TOOLS, check_local_enrollment=True)


if __name__ == "__main__":
    raise SystemExit(main())
