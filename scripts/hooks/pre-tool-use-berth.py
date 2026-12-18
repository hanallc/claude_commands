#!/usr/bin/env python3
"""Check Claude and Codex edits before the tool writes them."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import subprocess
import sys
from typing import cast


def _refuse(reason: str) -> int:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"cargo-berth refused this edit: {reason} Do not retry around it; "
                                    + "tell your unit director, who answers berth overlaps.",
    }}))
    return 0


def _native_claude_hook(raw: str) -> int:
    return subprocess.run(["cargo-berth", "hook", "pre-tool-use"], input=raw, text=True, check=False).returncode


def decide(raw: str, *, claude: bool = False) -> int:
    try:
        payload = cast(object, json.loads(raw))
    except ValueError:
        return _native_claude_hook(raw) if claude else 0
    fields = cast(dict[str, object], payload) if isinstance(payload, dict) else {}
    # Read the flag even if berth_bound fails to load.
    bound_environment = "UNIT_BERTH_BOUND"
    try:
        from scripts.lib.berth_bound import BOUND_PHASE_ENVIRONMENT

        bound_environment = BOUND_PHASE_ENVIRONMENT
        from scripts.hooks import berth_edit_check

        answer = berth_edit_check.check_edit(fields, claude=claude)
    except Exception as error:
        reason = f"The Berth edit check failed ({type(error).__name__}): {error}"
        if not claude:
            return _refuse(reason)
        if os.environ.get(bound_environment) == "1":
            print(reason, file=sys.stderr)
            return 2
        return _native_claude_hook(raw)
    if answer.native_claude:
        return _native_claude_hook(raw)
    return _refuse(answer.reason) if answer.reason else 0


def main() -> int:
    return decide(sys.stdin.read(), claude=sys.argv[1:] == ["--claude"])


if __name__ == "__main__":
    raise SystemExit(main())
