#!/usr/bin/env python3
"""Deny a Bash call whose git push is not alone, or whose new branch name origin holds.

scripts/hooks/git_guard.py has both checks and their causes.
"""
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sys

from scripts.hooks.git_guard import deny_reason


def main() -> None:
    reason = deny_reason(sys.stdin.read())
    if reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
        }}))


if __name__ == "__main__":
    main()
