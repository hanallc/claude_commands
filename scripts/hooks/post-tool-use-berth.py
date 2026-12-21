#!/usr/bin/env python3
"""Report a Codex worker's shell command to cargo-berth, after the command.

`pre-tool-use-berth.py` checks an `apply_patch` edit before it writes. A shell command (a heredoc, `sed -i`,
a redirect) writes with no patch, so cargo-berth sees no path before it. This hook runs for Codex
`PostToolUse` on `Bash`, after each shell command of a unit's worker (`berth_bound.edits_for_a_unit`).

1. It gives the payload to `cargo-berth hook post-tool-use`. cargo-berth compares the worktree with its
   saved content fingerprint, so a command that changed no file claims nothing. A changed file is
   widened into, or claimed for, the worker's reservation by cargo-berth itself.
2. The payload names the worker's berth identity (`CARGO_BERTH_SESSION_ID`, set by the pane launch) in
   place of the Codex session id, so the change goes to the worker's reservation.
3. When cargo-berth sets `berth.stop` (an incursion into a path of another unit, for example), the hook
   stops the worker's turn at once, with cargo-berth's reason. Any other answer goes to the worker as
   context, and the turn continues.

The hook adds no new refusal of its own: a missing or failed cargo-berth allows the command.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import sys

from scripts.herdr.pane_env import BERTH_SESSION_ENV
from scripts.lib import berth_bound  # noqa: E402

BERTH_HOOK = ("cargo-berth", "hook", "post-tool-use")
EVENT = "PostToolUse"


def _berth_answer(payload: dict[str, object], cwd: str) -> dict[str, object] | None:
    """Run the cargo-berth hook on the payload and read its one response object."""
    import json
    import subprocess
    from typing import cast

    try:
        result = subprocess.run(BERTH_HOOK, input=json.dumps(payload), capture_output=True, check=False,
                                text=True, cwd=cwd)
    except OSError:
        return None
    try:
        answer = cast(object, json.loads(result.stdout))
    except ValueError:
        return None
    return cast(dict[str, object], answer) if isinstance(answer, dict) else None


def _respond(answer: dict[str, object]) -> None:
    """Stop the worker's turn when cargo-berth says stop; else give its notice to the worker."""
    import json
    from typing import cast

    message = answer.get("systemMessage")
    detail_value = answer.get("hookSpecificOutput")
    detail = cast(dict[str, object], detail_value) if isinstance(detail_value, dict) else {}
    context = detail.get("additionalContext")
    summary = message if isinstance(message, str) else ""
    text = context if isinstance(context, str) and context else summary
    if not text:
        return
    verdict_value = detail.get("berth")
    verdict = cast(dict[str, object], verdict_value) if isinstance(verdict_value, dict) else {}
    if verdict.get("stop") is True:
        reason = (f"cargo-berth stopped this shell command's change: {text} Do not retry around it; "
                  + "tell your unit director, who answers berth overlaps.")
        print(json.dumps({"continue": False, "stopReason": reason, "decision": "block", "reason": reason}))
        return
    print(json.dumps({"systemMessage": summary or text,
                      "hookSpecificOutput": {"hookEventName": EVENT, "additionalContext": text}}))


def decide(raw: str) -> int:
    if not berth_bound.edits_for_a_unit() or os.environ.get("DOCUMENT_JOB"):
        return 0
    import json
    from typing import cast

    try:
        payload = cast(object, json.loads(raw))
    except ValueError:
        return 0
    fields = cast(dict[str, object], payload) if isinstance(payload, dict) else {}
    cwd = fields.get("cwd")
    if fields.get("tool_name") != "Bash" or not isinstance(cwd, str) or not cwd:
        return 0
    if fields.get("tool_target_is_remote") is True:
        # Codex says the command ran on another filesystem, so a local fingerprint would read the wrong files.
        return 0
    identity = os.environ.get(BERTH_SESSION_ENV)
    if identity:
        fields = {**fields, "session_id": identity}
    answer = _berth_answer(fields, cwd)
    if answer is not None:
        _respond(answer)
    return 0


def main() -> int:
    # Read the environment before stdin, so a session that is not a unit's worker costs nothing.
    return decide(sys.stdin.read()) if berth_bound.edits_for_a_unit() else 0


if __name__ == "__main__":
    raise SystemExit(main())
