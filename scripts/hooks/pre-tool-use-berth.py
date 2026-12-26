#!/usr/bin/env python3
"""Check Claude and Codex edits before the tool writes them.

Claude and Codex allow the edit when this hook does not end before their limit. So the hook has its own limit for all
its steps and its start: 25 seconds for Codex, which ends the hook after 30 seconds, and 90 seconds for Claude, which
waits 600 seconds. At this limit it refuses the edit and gives the reason, and the agent makes the same edit again.

If the timer fails, the check runs without a limit.

The edit and shell hooks name each holder once per file in a session. A refusal keeps all recorded orders.
The hook saves the reservation IDs after it sends the notice.

The hook sets CARGO_BERTH_NO_REMOTE_READ=1 for each cargo-berth command that it starts, so none makes a network read.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING, NamedTuple, cast

if TYPE_CHECKING:
    from pathlib import Path

    from scripts.hooks.berth_checked_record import HolderIds, Pending


class Answer(NamedTuple):
    """The complete answer of the hook. The hook prints it after its time limit is off, so it prints one answer."""

    code: int = 0
    output: str = ""
    errors: str = ""
    notices: tuple[tuple[Path, HolderIds], ...] = ()


ALLOWED = Answer()


def _deny(reason: str) -> Answer:
    return Answer(output=json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}) + "\n")


def _allow(notice: str) -> Answer:
    """Allow the edit and give the agent the notice."""
    return Answer(output=json.dumps({"systemMessage": notice, "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "additionalContext": notice,
    }}) + "\n") if notice else ALLOWED


def _refuse(reason: str) -> Answer:
    return _deny(f"cargo-berth refused this edit: {reason} Do not retry around it; "
                 + "tell your unit director, who answers berth overlaps.")


def _late(seconds: float) -> Answer:
    return _deny(f"The file reservation check did not finish in {seconds:g} seconds, so this edit was not made. "
                 + "The reservations were busy or the machine was slow. Wait one minute, then make the same edit again. "
                 + "If the check does not finish three times, tell your unit director.")


def _native_claude_hook(raw: str) -> Answer:
    result = subprocess.run(["cargo-berth", "hook", "pre-tool-use"], input=raw, capture_output=True, check=False,
                            encoding="utf-8", errors="replace")
    return Answer(result.returncode, result.stdout, result.stderr)


def _check(raw: str, *, claude: bool) -> Answer:
    try:
        payload = cast(object, json.loads(raw))
    except ValueError:
        return _native_claude_hook(raw) if claude else ALLOWED
    fields = cast(dict[str, object], payload) if isinstance(payload, dict) else {}
    # Read the flag even if berth_bound fails to load.
    bound_environment = "UNIT_BERTH_BOUND"
    try:
        from scripts.lib.berth_bound import BOUND_PHASE_ENVIRONMENT

        bound_environment = BOUND_PHASE_ENVIRONMENT
        from scripts.berth.holders import default_order_notice
        from scripts.hooks import berth_edit_check

        answer = berth_edit_check.check_edit(fields, claude=claude)
    except Exception as error:
        reason = f"The Berth edit check failed ({type(error).__name__}): {error}"
        if not claude:
            return _refuse(reason)
        if os.environ.get(bound_environment) == "1":
            return Answer(2, errors=reason + "\n")
        return _native_claude_hook(raw)
    if answer.native_claude:
        return _native_claude_hook(raw)
    if answer.reason:
        return _refuse(answer.reason)
    if not answer.default_orders:
        return ALLOWED
    from scripts.hooks.berth_checked_record import new_orders

    pending: Pending = {}
    notice = default_order_notice(new_orders(fields, answer.default_orders, pending))
    return _allow(notice)._replace(notices=tuple(pending.items())) if notice else ALLOWED


def _with_alerts(answer: Answer) -> Answer:
    """Add the alerts of cargo-berth to the answer. An alert changes no result."""
    try:
        from scripts.berth import alerts

        told = " ".join(alerts.take())
    except Exception:
        return answer  # Without this module, no check kept an alert.
    if not told:
        return answer
    if answer.code:
        return answer._replace(errors=f"{answer.errors}{told}\n")
    if not answer.output.strip():
        return _allow(told)._replace(errors=answer.errors)
    try:
        value = cast(object, json.loads(answer.output))
    except ValueError:
        return answer._replace(errors=f"{answer.errors}{told}\n")
    fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
    detail_value = fields.get("hookSpecificOutput")
    detail = cast(dict[str, object], detail_value) if isinstance(detail_value, dict) else {"hookEventName": "PreToolUse"}

    def added(old: object) -> str:
        return f"{old} {told}" if isinstance(old, str) and old else told

    if detail.get("permissionDecision") == "deny":
        detail["permissionDecisionReason"] = added(detail.get("permissionDecisionReason"))
    else:
        detail["additionalContext"] = added(detail.get("additionalContext"))
        fields["systemMessage"] = added(fields.get("systemMessage"))
    return answer._replace(output=json.dumps({**fields, "hookSpecificOutput": detail}) + "\n")


def _check_in_time(raw: str, *, claude: bool, whole_process: bool) -> Answer:
    now = time.monotonic()
    try:
        from scripts.lib import berth_bound, hook_limit

        seconds = berth_bound.CLAUDE_EDIT_SECONDS if claude else berth_bound.limit_seconds()
        ends = now + seconds - (hook_limit.process_age() if whole_process else 0)
    except Exception:
        return _check(raw, claude=claude)
    try:
        with hook_limit.time_limit(ends):
            return _check(raw, claude=claude)
    except hook_limit.OutOfTime:
        return _late(seconds)


def decide(raw: str, *, claude: bool = False, whole_process: bool = False) -> int:
    """Print the answer for this edit. With `whole_process`, the time limit also counts the start of the process."""
    answer = _with_alerts(_check_in_time(raw, claude=claude, whole_process=whole_process))
    _ = sys.stdout.write(answer.output)
    if answer.notices:
        from scripts.hooks.berth_checked_record import remember

        _ = sys.stdout.flush()
        remember(dict(answer.notices))
    _ = sys.stderr.write(answer.errors)
    return answer.code


def main() -> int:
    os.environ["CARGO_BERTH_NO_REMOTE_READ"] = "1"
    return decide(sys.stdin.read(), claude=sys.argv[1:] == ["--claude"], whole_process=True)


if __name__ == "__main__":
    raise SystemExit(main())
