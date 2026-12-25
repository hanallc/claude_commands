#!/usr/bin/env python3
"""Report the shell command of a Codex director or worker to cargo-berth, after the command.

`pre-tool-use-berth.py` checks an `apply_patch` edit before it writes. A shell command (a heredoc, `sed -i`,
a redirect) writes with no patch, so cargo-berth sees no path before it. This hook runs for Codex
`PostToolUse` on `Bash`, after each shell command of a unit or its worker (`berth_bound.edits_for_a_unit`).

1. It gives the payload to `cargo-berth hook post-tool-use`. cargo-berth compares the worktree with its
   saved content fingerprint, so a command that changed no file claims nothing. A changed file is
   widened into, or claimed for, the worker's reservation by cargo-berth itself.
2. The payload names the worker's berth identity (`CARGO_BERTH_SESSION_ID`, set by the pane launch) in
   place of the Codex session id, so the change goes to the worker's reservation. A director keeps its session id.
3. When cargo-berth sets `berth.stop`, the hook stops the worker's turn at once, with cargo-berth's reason.
   A stop only for an overlap with another holder is a notice, as in step 4 (the List producer, 2026-12-23, List 6006, under the
   words of nate of that day). `berth.stop_causes` names each cause. An older cargo-berth has no such field, and the
   hook then reads the lines of the text. The notice has the report of cargo-berth first, because cargo-berth tells an
   overlap one time. The hook then checks each changed path again and adds the result. That result can be a refusal, which stops the
   turn. A stop with a cause that the hook does not know stays a stop.
   Any other answer goes to the worker as context, and the turn continues.
4. When cargo-berth exits 0 and has nothing to report, the hook claims nothing for a read. An older cargo-berth prints
   nothing. A newer one answers `berth.stop` false with no message. The hook gives the new changed paths to the
   earlier check, which keeps each refusal that needs no claim (a path in no files list, a lost record, a bound role).
   An answer with a message that states `berth.foreign_held_files` gets this check too. The hook then records no new path
   as checked, except a file that other work protects, because cargo-berth can have claimed the path in that answer.
   It reads the board, which claims no path. A path that only another worktree holds is an overlap: the worker
   continues, both changes stay in the file, and the hook records no claim and no order. Its notice names the paths and
   the holder, and the director decides. The next shell command checks these paths again. This is the same in each
   repository. With a `default_answer` in its berth.toml, a `cargo-berth check` that meets another holder is clear and
   records that the first ready checkpoint merges first. One notice names the paths and the holders, and the worker continues.
   `berth.foreign_held_files` names each changed file that other work protects now. The hook checks such a file again,
   also when an earlier command checked it. So the worker gets a notice when other work takes the file later. A clear
   check (the director recorded an order) ends the checks of the file until no other work protects it.
   When `cargo-berth check` refuses a group of paths for an overlap, its free paths get one more check without the blocked
   paths, which claims them. When that check is not clear, the notice names them and the reason.
   Two kinds of path go to `cargo-berth check`: a path that this worktree and another one hold, and a path that this
   worktree released and then wrote again, which the check claims. A released path with no later write is not claimed.
   The release can be a plain, a kept (`--keep-work`) or an abandoned one. For the last two, a cargo-berth that
   does not state the release time states the last claim, so a write between that claim and the release also counts.
   With no readable board, the hook gives all new changed paths to the earlier check, as in step 5.
5. When the answer does not state `berth.stop` (an older cargo-berth, a failed call or output that is not
   readable), the hook keeps the earlier check: `git status` gives the changed paths, `berth_edit_check.check_edit`
   checks the paths that this Codex session did not check before, and a refusal stops the worker's turn.
   An overlap with another holder is a notice here too.
   The checked paths are recorded in a file in the worktree's git directory. A released path is recorded with its
   change time and its content, so a later write makes the hook check it again. A `touch`, a `chmod` that Git does
   not record, or a change of another file in the folder of a deleted path does not.
6. The hook has one time limit for all its steps and its start, a little shorter than the limit of Codex. At this limit
   it stops its steps and tells the worker. It clears the record of the checked paths, so the next shell command does the
   check again.
   After a fault in its check, it does the same. A clear after the limit or a fault has 2 seconds. When this clear does
   not end or fails, the hook does not start it again, and its text says that the next command can skip a file. A failed
   write of the record after the check gives the same text. A clear at a stop that does not end or fails gives it too.
   When that clear fails, the hook still does the check, and a refusal stops the turn.
   The answer of cargo-berth is read before the check, so the worker gets that answer in each case, and a stop stays a stop.
   cargo-berth can then hold a claim that the run state does not record. docs/direct/phase_reservation.md states what follows.

A check can also give an alert of cargo-berth, for example a worktree that it cannot read. The hook adds its text to each
of these answers, and the alert changes no result (scripts/berth/alerts.py).

The hook adds no new refusal of its own: a fail-open status allows the command.
It sets CARGO_BERTH_NO_REMOTE_READ=1 for each cargo-berth command that it starts, so none makes a network read.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import sys
import time

from scripts.herdr.pane_env import BERTH_SESSION_ENV
from scripts.lib import berth_bound, hook_limit  # noqa: E402

TYPE_CHECKING = False

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path
    from subprocess import CompletedProcess

    from scripts.hooks.berth_edit_check import Overlap

    # The recorded change time and content key of a released path.
    type Released = tuple[int, str]
    # The asked, the released and the unknown paths of a check after a silent answer, and its overlaps.
    type BoardPaths = tuple[list[str], dict[str, Released], set[str], tuple[Overlap, ...]]
    type Answer = dict[str, object]

# The record of a path that needs no second check in this Codex session.
CHECKED = 0
# The same for a path that other work protects, and whose check was clear.
CHECKED_HELD = 1
BERTH_HOOK = ("cargo-berth", "hook", "post-tool-use")
CHECKED_PREFIX = "berth-shell-checked-"
EVENT = "PostToolUse"
CAN_SKIP = "The next shell command can skip a file that an earlier command checked. Tell your unit director."
# The values of `berth.stop_causes` for an overlap with another holder.
OVERLAP_CAUSES = {"incursion", "scope_overlap"}
# An older cargo-berth has no field for the cause of a stop, so the hook reads its lines. These are the complete
# lines of cargo-berth for an overlap with another holder, and the lines that are no cause of a stop. A line of another
# form is an unknown cause, and the stop stays.
OVERLAP_LINES = (
    r"INCURSION: reservation .+ entered .+, held by .+; incident .+ STOP\. Resolve with .+ before making more changes\.",
    r"COLLISION: reservation .+ could not widen to .+ because .+ now holds the path\. STOP and resolve the overlap .+\.",
    r"POST-WRITE INCURSION: (nothing was reserved\. )?Post-write detection found changed paths .+ inside foreign "
    + r"reservations .+ to identify the affected reservations\."
    + r"( cargo-berth (reserved|added|found|recorded an overlap answer) .+| First-touch reservation .+ for later invocations\.)?",
)
NOTICE_LINES = (
    r"cargo-berth (reserved|added|found|recorded an overlap answer) .+",
    r"Automatically released reservation .+",
    r"TARGET MISSING: .+",
    r"Target .+ has no registered worktree cover; .+",
    r"Reservation .+ retains its previous merge protection: .+",
    r"INTEGRATION EVIDENCE LOST: .+",
    r"Retention-ref maintenance deferred: .+",
    r"Git refused deletion of the recorded HEAD reference .+",
)


def _git(cwd: str, *arguments: str) -> str | None:
    import subprocess

    try:
        # A file name can have bytes that are not UTF-8. Python gives the same bytes back to the file system.
        result = subprocess.run(["git", "-C", cwd, *arguments], capture_output=True, check=False, text=True,
                                encoding="utf-8", errors="surrogateescape")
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


def read_checked(record: Path) -> dict[str, int | Released]:
    """Read the checked paths, each with CHECKED, CHECKED_HELD or the change time and content key of a released path."""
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
    checked: dict[str, int | Released] = {}
    for path, state in cast(dict[str, object], value).items():
        if isinstance(state, int) and state in (CHECKED, CHECKED_HELD):
            checked[path] = state
        elif isinstance(state, list):
            match cast(list[object], state):
                case [int(time), str(content)]:
                    checked[path] = (time, content)
                case _:
                    pass
    return checked


def change_time(root: str, path: str) -> int | None:
    """The time in ns of the last change of the path; for a deleted path, of the nearest folder that exists.

    None when the system does not let this process read the time.
    """
    place = os.path.join(root, path)
    while True:
        try:
            return os.lstat(place).st_ctime_ns
        except (FileNotFoundError, NotADirectoryError):
            place = os.path.dirname(place)
        except OSError:
            return None


def content_key(root: str, path: str) -> str:
    """Name what Git records for the path: its content and its execute bit; "" when it is not a readable file."""
    import hashlib
    import stat

    place = os.path.join(root, path)
    try:
        mode = os.lstat(place).st_mode
        if stat.S_ISLNK(mode):
            return "link:" + os.readlink(place)
        if not stat.S_ISREG(mode):
            return ""
        with open(place, "rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
    except (FileNotFoundError, NotADirectoryError):
        return "deleted"
    except OSError:
        return ""
    return ("program:" if mode & stat.S_IXUSR else "file:") + digest


def released_state(root: str, path: str) -> Released | None:
    """Read the change time and the content key; None without a readable time.

    A change during the read gives no key, so the next check sees it.
    """
    changed = change_time(root, path)
    if changed is None:
        return None
    content = content_key(root, path)
    return changed, content if change_time(root, path) == changed else ""


def _is_unchanged(root: str, path: str, state: int | Released) -> bool:
    """Tell if a recorded path needs no new check. Its content is read only when its change time is different."""
    if isinstance(state, int):
        return True
    changed, content = state
    now = change_time(root, path)
    return now is not None and (now == changed or bool(content) and content_key(root, path) == content)


def _stop_answer(text: str) -> Answer:
    return {"continue": False, "stopReason": text, "decision": "block", "reason": text}


def _notice(summary: str, text: str) -> Answer:
    return {"systemMessage": summary, "hookSpecificOutput": {"hookEventName": EVENT, "additionalContext": text}}


def _overlap_notice(root: str, overlaps: tuple[Overlap, ...]) -> Answer:
    """Name the paths and the holders. The worker continues, and the director decides."""
    from pathlib import Path

    from scripts.berth.alerts import HOLDER_UNREAD
    from scripts.berth.holders import FileSentence, Refusal, ShortPart, held_files, notice_in_limit, show_holders

    def named(overlap: Overlap) -> str:
        held = f"{', '.join(overlap.paths)}: {overlap.holders.text()}."
        free = overlap.unclaimed
        return f"{held} The check of {', '.join(free.paths)} was not clear: {free.refusal}" if free.paths else held

    intro = "Other work holds files that this worktree changed"
    next_step = ("Continue your work. Both changes stay in the files. No claim and no order was recorded for these files. "
                 + "Send your unit director these file names and the name of the holder. The director decides the order. "
                 + "The next shell command checks these files again.")
    short: list[ShortPart] = [
        FileSentence(f"{intro}:", held_files((overlap.paths, overlap.holders) for overlap in overlaps))]
    if unclaimed := [overlap.unclaimed for overlap in overlaps if overlap.unclaimed.paths]:
        free = dict.fromkeys(path for each in unclaimed for path in each.paths)
        refusals = list(dict.fromkeys(each.refusal for each in unclaimed))
        # The refusal of an unread worktree tells what to do, so the short form keeps all of it.
        unread = [refusal for refusal in refusals if refusal.startswith(f"{HOLDER_UNREAD}: ")]
        short += [FileSentence("The check of", tuple(free), " was not clear:"), *unread]
        if others := [refusal for refusal in refusals if refusal not in unread]:
            short.append(Refusal(" ".join(others)))
    text = notice_in_limit(f"{intro}. {' '.join(map(named, overlaps))} {next_step}",
                           [*short, next_step, show_holders([Path(root)])])
    return _notice(text, text)


def _legacy_stop(reason: str) -> Answer:
    text = (f"cargo-berth refused the files that this shell command changed: {reason} Do not retry around it; "
            + "tell your unit director, who answers berth overlaps.")
    return _stop_answer(text)


def _record_place(fields: dict[str, object], cwd: str) -> tuple[str, Path] | None:
    """Find the worktree root and the record of the checked paths of this Codex session."""
    session = fields.get("session_id")
    if not isinstance(session, str) or not session or (places := repository(cwd)) is None:
        return None
    root, git_dir = places
    return root, checked_record(git_dir, session)


def _write_record(record: Path, paths: Mapping[str, int | Released]) -> None:
    """Write the record. A failed write raises OSError: the old record can stay, and the next command can skip a path."""
    import json

    from scripts.lib.atomic_file import write_text_atomic

    write_text_atomic(record, json.dumps(paths, sort_keys=True))


def _forget_checked(fields: dict[str, object], cwd: str) -> None:
    """Clear each checked path, so the next check reads it again. A released path keeps its state."""
    if (place := _record_place(fields, cwd)) is None:
        return
    recorded = read_checked(place[1])
    kept = {path: state for path, state in recorded.items() if not isinstance(state, int)}
    if kept != recorded:
        _write_record(place[1], kept)


def _paths_to_check(root: str, paths: list[str], rewritten: set[str]) -> BoardPaths | None:
    """Read the board, which claims no path, and find the paths that cargo-berth must check.

    The overlaps have the paths that another worktree blocks and that no active reservation of this worktree covers.
    `asked` has the paths that both cover, and the paths that this worktree released and then wrote again.
    `rewritten` has the paths whose content changed after this hook recorded them as released. For any other path,
    a change time after the release shows the write.
    `released` has the state of each released path with no known later write. `unknown` has each released path
    whose change time is not readable. None without a board.
    """
    from pathlib import Path

    from scripts.berth.holders import held_paths
    from scripts.hooks import berth_edit_check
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
    released: dict[str, Released] = {}
    unknown: set[str] = set()
    blocked: list[str] = []
    for path in paths:
        holders = [entry for entry in own if entry.covers(path)]
        active = any(entry.lifecycle == "active" for entry in holders)
        if any(entry.blocks_foreign(path) for entry in foreign):
            (asked if active else blocked).append(path)
            continue
        if not holders or active:
            continue
        state = released_state(root, path)
        if state is None:
            unknown.add(path)
            continue
        releases = [entry.last_activity_ns for entry in holders if entry.last_activity_ns is not None]
        if path in rewritten or releases and state[0] > max(releases):
            asked.append(path)
        else:
            released[path] = state
    overlaps = tuple(berth_edit_check.Overlap(found, holders) for found, holders in held_paths(blocked, foreign))
    return asked, released, unknown, overlaps


def _legacy_check(fields: dict[str, object], cwd: str, *, silent: bool = False,
                  protected: list[str] | None = None, reported: bool = False) -> Answer | None:
    """The earlier check, for an answer that states no `berth.stop`: refuse new changed paths by `check_edit`.

    `check_edit` claims a path that no reservation has. With `silent` and a readable board, only the paths of
    `_paths_to_check` go to cargo-berth, and every path gets the other refusals. An overlap with another holder
    records nothing and gives a notice. `protected` has the changed files that other work protects now, or None when
    cargo-berth does not state them. Such a file gets a new check until one check of it is clear.
    With `reported`, cargo-berth gave a text and can have claimed a path. The record then gets no new CHECKED path, so a
    write after a release is checked.
    """
    from pathlib import Path

    if (place := _record_place(fields, cwd)) is None:
        return None
    root, record = place
    changed = changed_paths(root)
    recorded = {path: state for path, state in read_checked(record).items() if path in changed}
    checked = {path: state for path, state in recorded.items() if _is_unchanged(root, path, state)}
    rewritten = recorded.keys() - checked.keys()
    held_now = set(protected or ())
    if protected is not None:
        # A file that no other work protects now gets a new check when other work takes it again.
        checked = {path: CHECKED if state == CHECKED_HELD and path not in held_now else state
                   for path, state in checked.items() if state == CHECKED_HELD or path not in held_now}
    new = sorted(changed - checked.keys())
    if not new:
        if checked != recorded:
            _write_record(record, checked)
        return None
    from scripts.berth.holders import default_order_notice
    from scripts.hooks import berth_edit_check

    def absolute(paths: list[str]) -> list[str]:
        return [str(Path(root) / path) for path in paths]

    found = _paths_to_check(root, new, rewritten)
    asked, released, unknown, overlaps = found or (None, dict[str, "Released"](), set[str](), ())
    if found is not None and not silent:
        # cargo-berth gave no verdict, so each path that no other worktree holds goes to it.
        held = {path for overlap in overlaps for path in overlap.paths}
        asked, released, unknown = [path for path in new if path not in held], {}, set[str]()
    answer = berth_edit_check.check_edit(fields, root, absolute(new),
                                         asked=None if asked is None else absolute(asked), may_order=False)
    if answer.reason:
        return _legacy_stop(answer.reason)
    overlaps += answer.overlaps
    notice = _overlap_notice(root, overlaps) if overlaps else None
    if recorded_order := default_order_notice(answer.default_orders):
        notice = _with_check(recorded_order, recorded_order, notice)
    if answer.ledger_unread:
        return notice
    # The next command checks these paths again. An earlier record stays, because it shows the later write.
    later = {path for overlap in overlaps for path in (*overlap.paths, *overlap.unclaimed.paths)} | unknown
    kept = {path: state for path, state in recorded.items() if path in later and not isinstance(state, int)}
    done = {path: CHECKED_HELD if path in held_now else CHECKED for path in new
            if path not in later and (path in held_now or not reported)}
    try:
        _write_record(record, {**checked, **kept, **done, **released})
    except OSError as fault:
        lost = _not_forgotten(f"ended, but its record was not written: {_named(fault)}")
        return _with_check(str(notice["systemMessage"]), str(notice["systemMessage"]), lost) if notice else lost
    return notice


def _run_berth_hook(payload: dict[str, object], cwd: str, seconds: float) -> CompletedProcess[str] | None:
    """Give the payload to the cargo-berth hook; None when it does not start. It raises TimeoutExpired at the time limit."""
    import json
    import subprocess

    try:
        return subprocess.run(BERTH_HOOK, input=json.dumps(payload), capture_output=True, check=False,
                              encoding="utf-8", errors="replace", cwd=cwd, timeout=seconds)
    except OSError:
        return None


def _found_no_change(result: CompletedProcess[str] | None) -> bool:
    """Tell if cargo-berth ended well and said nothing, the answer of an older one with nothing to report."""
    return result is not None and result.returncode == 0 and not result.stdout.strip()


def _berth_answer(result: CompletedProcess[str] | None) -> Answer | None:
    """Read the one response object of the cargo-berth hook."""
    import json
    from typing import cast

    if result is None:
        return None
    try:
        answer = cast(object, json.loads(result.stdout))
    except ValueError:
        return None
    return cast("Answer", answer) if isinstance(answer, dict) else None


def _verdict(answer: Answer | None) -> dict[str, object]:
    """Read `hookSpecificOutput.berth`; empty when the answer does not have it (an older cargo-berth)."""
    from typing import cast

    detail_value = answer.get("hookSpecificOutput") if answer is not None else None
    detail = cast(dict[str, object], detail_value) if isinstance(detail_value, dict) else {}
    verdict = detail.get("berth")
    return cast(dict[str, object], verdict) if isinstance(verdict, dict) else {}


def _names(verdict: dict[str, object], field: str) -> list[str] | None:
    """Read a list of names of the verdict; None when cargo-berth does not state it."""
    from typing import cast

    value = verdict.get(field)
    return [str(name) for name in cast(list[object], value)] if isinstance(value, list) else None


def _is_overlap_only(causes: list[str] | None, text: str) -> bool:
    """Tell if the stop of cargo-berth has an overlap with another holder as its only cause.

    An older cargo-berth states no causes, but it gives each cause its own line. A cause or a line that this hook does
    not know keeps the stop.
    """
    import re

    if causes is not None:
        return bool(causes) and OVERLAP_CAUSES.issuperset(causes)
    lines = [line for line in text.splitlines() if not any(re.fullmatch(form, line) for form in NOTICE_LINES)]
    return bool(lines) and all(any(re.fullmatch(form, line) for form in OVERLAP_LINES) for line in lines)


def _said(answer: Answer | None) -> tuple[str, str]:
    """Read the short and the full text of cargo-berth."""
    from typing import cast

    if answer is None:
        return "", ""
    message = answer.get("systemMessage")
    detail_value = answer.get("hookSpecificOutput")
    detail = cast(dict[str, object], detail_value) if isinstance(detail_value, dict) else {}
    context = detail.get("additionalContext")
    summary = message if isinstance(message, str) else ""
    text = context if isinstance(context, str) and context else summary
    return summary or text, text


def _with_check(summary: str, text: str, found: Answer | None) -> Answer:
    """Add the result of the check of the changed paths to the text of cargo-berth."""
    if found is None:
        return _notice(summary, text)
    if "stopReason" in found:
        return _stop_answer(f"{text} {found['stopReason']}")
    return _notice(f"{summary} {found['systemMessage']}", f"{text} {found['systemMessage']}")


def _overlap_answer(text: str, found: Answer | None) -> Answer:
    """Give the report of cargo-berth to the worker, then the result of the check of all changed paths.

    cargo-berth tells an overlap one time, so its text is in each answer.
    """
    told = ("cargo-berth reports an overlap with other work. The overlap stops no work, also where the report says STOP. "
            + f"Send the report to your unit director, who decides the order: {text}")
    return _with_check(told, told, found)


def _clear_fault(fields: dict[str, object], cwd: str, ends: float) -> Exception | hook_limit.OutOfTime | None:
    """Clear the record of the checked paths. Return what stopped the clear: a fault, or OutOfTime at the time limit."""
    try:
        with hook_limit.time_limit(ends):
            _forget_checked(fields, cwd)
    except (Exception, hook_limit.OutOfTime) as fault:
        return fault
    return None


def _named(fault: BaseException) -> str:
    return f"{type(fault).__name__}: {fault}"


def _cause(fault: BaseException) -> str:
    if isinstance(fault, hook_limit.OutOfTime):
        return f"did not finish in {berth_bound.limit_seconds():g} seconds"
    return f"failed: {_named(fault)}"


def _not_forgotten(cause: str) -> Answer:
    """Tell the worker that the old record can stay."""
    text = f"The check of the changed files {cause}. {CAN_SKIP}"
    return _notice(text, text)


def _unfinished(fields: dict[str, object], cwd: str, fault: BaseException) -> Answer:
    """Tell the worker that the check did not end, and make the next command check each path."""
    # A second try of this clear can wait or fail too, so there is none.
    if _clear_fault(fields, cwd, time.monotonic() + berth_bound.CLEAR_SECONDS) is not None:
        return _not_forgotten(_cause(fault))
    director = "" if isinstance(fault, hook_limit.OutOfTime) else " Tell your unit director."
    text = f"The check of the changed files {_cause(fault)}. The next shell command does this check again.{director}"
    return _notice(text, text)


def _with_clear(fault: Exception | hook_limit.OutOfTime | None, found: Answer | None) -> Answer | None:
    """Add what stopped the clear at a stop to the result of the check. CAN_SKIP is in the text one time."""
    if fault is None:
        return found
    cause = _cause(fault) if isinstance(fault, hook_limit.OutOfTime) else f"could not clear its record: {_named(fault)}"
    text = f"The check of the changed files {cause}."
    if CAN_SKIP not in str(found):
        text += f" {CAN_SKIP}"
    return _with_check(text, text, found)


def _run_step(step: Callable[[], Answer | None], fields: dict[str, object], cwd: str, ends: float) -> Answer | None:
    """Run the check. At the time limit or after a fault, stop it and return the notice of `_unfinished`.

    The answer of cargo-berth is read before this step, so the caller always has that answer.
    """
    try:
        with hook_limit.time_limit(ends):
            return step()
    except (Exception, SystemExit, hook_limit.OutOfTime) as fault:
        return _unfinished(fields, cwd, fault)


def _check_command(fields: dict[str, object], cwd: str, *, whole_process: bool) -> Answer | None:
    """Give the command to cargo-berth, then do the earlier check when its answer asks for it.

    The turn stops when cargo-berth says stop. A stop only for an overlap gives a notice, and the turn continues.
    """
    from subprocess import TimeoutExpired

    ends = time.monotonic() + berth_bound.limit_seconds() - (hook_limit.process_age() if whole_process else 0)
    identity = os.environ.get(BERTH_SESSION_ENV)
    try:
        result = _run_berth_hook({**fields, "session_id": identity} if identity else fields, cwd, ends - time.monotonic())
    except TimeoutExpired:
        return _unfinished(fields, cwd, hook_limit.OutOfTime())
    answer = _berth_answer(result)
    verdict = _verdict(answer)
    stop = verdict.get("stop") if isinstance(verdict.get("stop"), bool) else None
    protected = _names(verdict, "foreign_held_files")
    summary, text = _said(answer)
    if stop is False and text and protected is None:
        return _notice(summary, text)
    # An overlap can be one of the causes of a stop, so the next check reads each path again.
    clear_fault = _clear_fault(fields, cwd, ends) if stop else None
    if stop and not _is_overlap_only(_names(verdict, "stop_causes"), text):
        told = (f"cargo-berth stopped this shell command's change: {text or 'it gave no reason.'} Do not retry "
                + "around it; tell your unit director, who answers berth overlaps.")
        lost = _with_clear(clear_fault, None)
        return _stop_answer(told if lost is None else f"{told} {lost['systemMessage']}")
    found = None
    # After a clear that failed, there is time for the check, and its refusal stops the turn.
    if not isinstance(clear_fault, hook_limit.OutOfTime):
        silent = stop is not None or _found_no_change(result)
        reported = stop is not None and bool(text)
        found = _run_step(lambda: _legacy_check(fields, cwd, silent=silent, protected=protected, reported=reported),
                          fields, cwd, ends)
    if stop:
        return _overlap_answer(text, _with_clear(clear_fault, found))
    return _with_check(summary, text, found) if stop is False and text else found


def _with_alerts(answer: Answer | None) -> Answer | None:
    """Add the alerts of cargo-berth that the check kept. An alert changes no result."""
    from scripts.berth import alerts

    told = " ".join(alerts.take())
    if not told:
        return answer
    if answer is None:
        return _notice(told, told)
    if "stopReason" in answer:
        return _stop_answer(f"{answer['stopReason']} {told}")
    summary, text = _said(answer)
    return _notice(f"{summary} {told}", f"{text} {told}")


def decide(raw: str, *, whole_process: bool = False) -> int:
    """Print the answer for this command. With `whole_process`, the time limit also counts the start of the process."""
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
    answer = _with_alerts(_check_command(fields, cwd, whole_process=whole_process))
    if answer is not None:
        print(json.dumps(answer))
    return 0


def main() -> int:
    os.environ["CARGO_BERTH_NO_REMOTE_READ"] = "1"
    # Read the environment before stdin, so a session that is not a unit's worker costs nothing.
    return decide(sys.stdin.read(), whole_process=True) if berth_bound.edits_for_a_unit() else 0


if __name__ == "__main__":
    raise SystemExit(main())
