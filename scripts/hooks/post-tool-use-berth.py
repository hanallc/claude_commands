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
4. When cargo-berth exits 0 and prints nothing, the hook claims nothing for a read. It gives the new changed paths to the
   earlier check, which keeps each refusal that needs no claim (a path in no files list, a lost record, a bound role).
   It reads the board, which claims no path. Two kinds of path go to `cargo-berth check`: a path that a reservation
   of another worktree blocks, whose refusal stops the worker's turn, and a path that this worktree released
   and then wrote again, which the check claims. A released path with no later write is not claimed.
   The release can be a plain, a kept (`--keep-work`) or an abandoned one. For the last two, a cargo-berth that
   does not state the release time states the last claim, so a write between that claim and the release also counts.
   With no readable board, the hook gives all new changed paths to the earlier check, as in step 5.
5. When the answer does not state `berth.stop` (an older cargo-berth, a failed call or output that is not
   readable), the hook keeps the earlier check: `git status` gives the changed paths, `berth_edit_check.check_edit`
   checks the paths that this Codex session did not check before, and a refusal stops the worker's turn.
   The checked paths are recorded in a file in the worktree's git directory. A released path is recorded with its
   change time, so a later write makes the hook check it again.

The hook adds no new refusal of its own: a fail-open status allows the command.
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

TYPE_CHECKING = False

if TYPE_CHECKING:
    from pathlib import Path
    from subprocess import CompletedProcess

# The recorded change time of a path that needs no second check in this Codex session.
CHECKED = 0
BERTH_HOOK = ("cargo-berth", "hook", "post-tool-use")
CHECKED_PREFIX = "berth-shell-checked-"
EVENT = "PostToolUse"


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


def read_checked(record: Path) -> dict[str, int]:
    """Read the checked paths, each with CHECKED or the change time of a released path."""
    import json
    from typing import cast

    try:
        value = cast(object, json.loads(record.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    if isinstance(value, list):  # The record of an earlier hook has the paths only.
        return {path: CHECKED for path in cast(list[object], value) if isinstance(path, str)}
    if not isinstance(value, dict):
        return {}
    return {path: time for path, time in cast(dict[str, object], value).items() if isinstance(time, int)}


def change_time(root: str, path: str) -> int:
    """The time in ns of the last change of the path; for a deleted path, of the nearest folder that exists."""
    place = os.path.join(root, path)
    while True:
        try:
            return os.lstat(place).st_ctime_ns
        except (FileNotFoundError, NotADirectoryError):
            place = os.path.dirname(place)


def _legacy_stop(reason: str) -> None:
    import json

    text = (f"cargo-berth refused the files that this shell command changed: {reason} Do not retry around it; "
            + "tell your unit director, who answers berth overlaps.")
    print(json.dumps({"continue": False, "stopReason": text, "decision": "block", "reason": text}))


def _paths_to_check(root: str, paths: list[str]) -> tuple[list[str], dict[str, int]] | None:
    """Read the board, which claims no path, and find the paths that cargo-berth must check.

    These are the paths that a reservation of another worktree blocks, and the paths that this worktree
    released and then wrote again. The second value has each released path with no later write, and its change
    time. None without a board.
    """
    from pathlib import Path

    from scripts.lib import berth_board

    board = berth_board.read_board(Path(root))
    if isinstance(board, berth_board.BoardUnavailable):
        return None
    home = Path(root).resolve()
    own: list[berth_board.Reservation] = []
    foreign: list[berth_board.Reservation] = []
    for entry in board.reservations():
        (own if entry.holder_worktree_root.resolve() == home else foreign).append(entry)
    asked: list[str] = []
    released: dict[str, int] = {}
    for path in paths:
        if any(entry.blocks_foreign(path) for entry in foreign):
            asked.append(path)
            continue
        holders = [entry for entry in own if entry.covers(path)]
        if not holders or any(entry.lifecycle == "active" for entry in holders):
            continue
        changed = change_time(root, path)
        releases = [entry.last_activity_ns for entry in holders if entry.last_activity_ns is not None]
        if releases and changed > max(releases):
            asked.append(path)
        else:
            released[path] = changed
    return asked, released


def _legacy_check(fields: dict[str, object], cwd: str, *, silent: bool = False) -> None:
    """The earlier check, for an answer that states no `berth.stop`: refuse new changed paths by `check_edit`.

    `check_edit` claims a path that no reservation has. With `silent` and a readable board, only the paths of
    `_paths_to_check` go to cargo-berth, and every path gets the other refusals.
    """
    import json
    from pathlib import Path

    session = fields.get("session_id")
    if not isinstance(session, str) or not session:
        return
    places = repository(cwd)
    if places is None:
        return
    root, git_dir = places
    changed = changed_paths(root)
    record = checked_record(git_dir, session)
    checked = {path: time for path, time in read_checked(record).items()
               if path in changed and (time == CHECKED or time == change_time(root, path))}
    new = sorted(changed - checked.keys())
    if not new:
        return
    from scripts.hooks import berth_edit_check
    from scripts.lib.atomic_file import write_text_atomic

    def absolute(paths: list[str]) -> list[str]:
        return [str(Path(root) / path) for path in paths]

    found = _paths_to_check(root, new) if silent else None
    asked, released = found or (None, dict[str, int]())
    answer = berth_edit_check.check_edit(fields, root, absolute(new),
                                         asked=None if asked is None else absolute(asked))
    if answer.reason:
        _legacy_stop(answer.reason)
        return
    if answer.ledger_unread:
        return
    try:
        write_text_atomic(record, json.dumps({**checked, **dict.fromkeys(new, CHECKED), **released}, sort_keys=True))
    except OSError:
        pass


def _run_berth_hook(payload: dict[str, object], cwd: str) -> CompletedProcess[str] | None:
    """Give the payload to the cargo-berth hook; None when it does not start."""
    import json
    import subprocess

    try:
        return subprocess.run(BERTH_HOOK, input=json.dumps(payload), capture_output=True, check=False,
                              text=True, cwd=cwd)
    except OSError:
        return None


def _found_no_change(result: CompletedProcess[str] | None) -> bool:
    """Tell if cargo-berth ended well and said nothing, its answer for a command that changed no file."""
    return result is not None and result.returncode == 0 and not result.stdout.strip()


def _berth_answer(result: CompletedProcess[str] | None) -> dict[str, object] | None:
    """Read the one response object of the cargo-berth hook."""
    import json
    from typing import cast

    if result is None:
        return None
    try:
        answer = cast(object, json.loads(result.stdout))
    except ValueError:
        return None
    return cast(dict[str, object], answer) if isinstance(answer, dict) else None


def _stated_stop(answer: dict[str, object] | None) -> bool | None:
    """Read `hookSpecificOutput.berth.stop`; None when the answer does not state it (an older cargo-berth)."""
    from typing import cast

    detail_value = answer.get("hookSpecificOutput") if answer is not None else None
    detail = cast(dict[str, object], detail_value) if isinstance(detail_value, dict) else {}
    verdict_value = detail.get("berth")
    verdict = cast(dict[str, object], verdict_value) if isinstance(verdict_value, dict) else {}
    stop = verdict.get("stop")
    return stop if isinstance(stop, bool) else None


def _respond(answer: dict[str, object], stop: bool) -> None:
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
    if stop:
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
    result = _run_berth_hook({**fields, "session_id": identity} if identity else fields, cwd)
    if _found_no_change(result):
        _legacy_check(fields, cwd, silent=True)
        return 0
    answer = _berth_answer(result)
    stop = _stated_stop(answer)
    if answer is not None and stop is not None:
        _respond(answer, stop)
    else:
        _legacy_check(fields, cwd)
    return 0


def main() -> int:
    # Read the environment before stdin, so a session that is not a unit's worker costs nothing.
    return decide(sys.stdin.read()) if berth_bound.edits_for_a_unit() else 0


if __name__ == "__main__":
    raise SystemExit(main())
