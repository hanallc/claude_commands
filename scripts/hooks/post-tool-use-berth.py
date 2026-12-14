#!/usr/bin/env python3
"""Check the files that a Codex worker's shell command changed against cargo-berth, after the command.

`pre-tool-use-berth.py` checks an `apply_patch` edit before it writes. A shell command (a heredoc, `sed -i`,
a redirect) writes with no patch, so cargo-berth saw no path and made no claim. This hook runs for Codex
`PostToolUse` on `Bash`, after each shell command of a unit's worker (`berth_bound.edits_for_a_unit`).

1. It reads the changed paths of the command's repository: `git status`, untracked files included,
   ignored files excluded.
2. It drops the paths that an earlier command of the same Codex session already checked clear. The
   record of those paths is a file in the worktree's git directory, so it goes with the worktree.
3. When no path is left, it ends: a command that changed no new file costs one git call and no import
   of the berth code.
4. Otherwise it gives the new paths to `berth_edit_check.refusal`, the same check that the edit hook
   makes. A clear answer claims the paths and records them as checked.
5. A refusal (a path of another unit, for example) stops the worker's turn at once, with the reason.
   The refused path stays unchecked, so each later shell command stops the worker again until the
   director resolves it.

The hook adds no new allow and no new refusal: a fail-open status allows, as in the edit hook.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import sys

from scripts.lib import berth_bound  # noqa: E402

TYPE_CHECKING = False

if TYPE_CHECKING:
    from pathlib import Path

CHECKED_PREFIX = "berth-shell-checked-"


def _git(cwd: str, *arguments: str) -> str | None:
    import subprocess

    try:
        result = subprocess.run(["git", "-C", cwd, *arguments], capture_output=True, check=False, text=True)
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def repository(cwd: str) -> tuple[str, str] | None:
    """Find the worktree root and its git directory above cwd, without a git process."""
    folder = os.path.abspath(cwd)
    while True:
        marker = os.path.join(folder, ".git")
        if os.path.isdir(marker):
            return folder, marker
        if os.path.isfile(marker):
            try:
                with open(marker, encoding="utf-8") as pointer:
                    line = pointer.readline().strip()
            except OSError:
                return None
            if not line.startswith("gitdir: "):
                return None
            return folder, os.path.normpath(os.path.join(folder, line.removeprefix("gitdir: ")))
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


def changed_paths(root: str) -> set[str]:
    """Read the paths that differ from HEAD, untracked files included, relative to the repository root."""
    status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
    if status is None:
        return set()
    return {entry[3:] for entry in status.split("\0") if len(entry) > 3}


def checked_record(git_dir: str, session: str) -> Path:
    import hashlib
    from pathlib import Path

    return Path(git_dir) / (CHECKED_PREFIX + hashlib.sha256(session.encode()).hexdigest()[:16] + ".json")


def read_checked(record: Path) -> set[str]:
    import json
    from typing import cast

    try:
        value = cast(object, json.loads(record.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return set()
    return {path for path in cast(list[object], value) if isinstance(path, str)} if isinstance(value, list) else set()


def _stop(reason: str) -> None:
    import json

    text = (f"cargo-berth refused the files that this shell command changed: {reason} Do not retry around it; "
            + "tell your unit director, who answers berth overlaps.")
    print(json.dumps({"continue": False, "stopReason": text, "decision": "block", "reason": text}))


def decide(raw: str) -> int:
    if not berth_bound.edits_for_a_unit() or os.environ.get("DOCUMENT_JOB"):
        return 0
    import json
    from pathlib import Path
    from typing import cast

    try:
        payload = cast(object, json.loads(raw))
    except ValueError:
        return 0
    fields = cast(dict[str, object], payload) if isinstance(payload, dict) else {}
    cwd = fields.get("cwd")
    session = fields.get("session_id")
    if fields.get("tool_name") != "Bash" or not isinstance(cwd, str) or not isinstance(session, str) or not session:
        return 0
    if fields.get("tool_target_is_remote") is True:
        # Codex says the command ran on another filesystem, so a local git status would read the wrong files.
        return 0
    places = repository(cwd)
    if places is None:
        return 0
    root, git_dir = places
    changed = changed_paths(root)
    record = checked_record(git_dir, session)
    checked = read_checked(record) & changed
    new = sorted(changed - checked)
    if not new:
        return 0
    from scripts.hooks import berth_edit_check
    from scripts.lib.atomic_file import write_text_atomic

    answer = berth_edit_check.check_edit(fields, root, [str(Path(root) / path) for path in new])
    if answer.reason:
        _stop(answer.reason)
        return 0
    if answer.ledger_unread:
        return 0
    try:
        write_text_atomic(record, json.dumps(sorted(checked | set(new))))
    except OSError:
        pass
    return 0


def main() -> int:
    # Read the environment before stdin, so a session that is not a unit's worker costs no import.
    return decide(sys.stdin.read()) if berth_bound.edits_for_a_unit() else 0


if __name__ == "__main__":
    raise SystemExit(main())
