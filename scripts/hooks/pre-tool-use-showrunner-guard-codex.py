#!/usr/bin/env python3
"""Apply the showrunner guard to a Codex tool call."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys
from typing import TYPE_CHECKING, TypedDict, Unpack

from scripts.hooks.showrunner_guard_deadline import GuardMembership, probe_codex_enrollment

if TYPE_CHECKING:
    from scripts.hooks.showrunner_guard import ConfiguredBudget, Policy, Resolver


class PolicyInputs(TypedDict, total=False):
    resolver: Resolver
    policy: Policy
    policy_timeout_seconds: float | ConfiguredBudget


def main(**inputs: Unpack[PolicyInputs]) -> int:
    raw = sys.stdin.read()
    probe = probe_codex_enrollment(raw, check_legacy="resolver" not in inputs)
    if probe is not None and probe.member is GuardMembership.UNENROLLED:
        return 0

    from scripts.hooks.showrunner_guard import codex_front, emit

    emit(codex_front(raw, probe=probe, **inputs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
