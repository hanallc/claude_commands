"""Make the shared rows of the status line: one file with the fields of every session (List 5965).

statusline.sh reads the file for each session and starts this program when the rows are old.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import signal
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

from scripts.lib import atomic_file, file_lock
from scripts.production.development_roles import is_test_kind

if TYPE_CHECKING:
    from scripts.production import staff

# The Codex footer names its account home here.
CODEX_HOME_VARIABLE = "STATUSLINE_CODEX_HOME"
# A read that hangs ends after this time and releases the lock; the lines then say Unavailable.
READ_LIMIT_SECONDS = 30
CLAIM_NAMES = "claim-*"


class SharedRows(TypedDict):
    """The fields of every session. Each session has its assignment, color role and review count."""

    key: str
    at: float
    for_you: str
    rebuild: str
    sessions: dict[str, tuple[str, str, str]]
    codex_accounts: dict[str, str]


def assignment(record: staff.StaffSnapshot, session_id: str) -> tuple[str, str]:
    """Return the assignment text and its color role."""
    row = record.by_current_session(session_id)
    if row is None:
        return "unassigned", "unassigned"
    if is_test_kind(row.kind):
        return f"{row.name} {row.kind}", row.kind
    if row.kind == "showrunner":
        return f"{row.name} showrunner", "showrunner"
    if row.kind == "worker":
        return "worker", "worker"
    if row.kind == "producer":
        return f"{row.name} the producer", "producer"
    parent = record.parent_of(row)
    label = f"{row.name} unit"
    if parent is not None:
        label += f" for {parent.name}"
    return label, "unit-director"


def staff_record(text: str) -> staff.StaffSnapshot | None:
    """Read staff rows without requiring each parent row in the display snapshot. None means unreadable."""
    from scripts.production import staff

    try:
        value = cast(dict[str, object], json.loads(text))
        if value["schema"] not in (1, 2):
            raise ValueError("Unknown staff schema.")
        rows = value["rows"]
        if not isinstance(rows, list):
            raise ValueError("Staff rows must be a list.")
        return staff.StaffSnapshot(tuple(staff.StaffRow.from_json(row) for row in cast(list[object], rows)))
    except (ValueError, KeyError, TypeError, staff.StaffUnreadable):
        return None


def read_staff(path: Path) -> staff.StaffSnapshot | None:
    try:
        return staff_record(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return None


def session_rows(members: staff.StaffSnapshot | None) -> dict[str, tuple[str, str, str]]:
    """Give each session its assignment and the review count under its staff ID. Other sessions are unassigned."""
    from scripts.statusline import adhoc_items

    rows: dict[str, tuple[str, str, str]] = {}
    if members is not None:
        rows = {session: (*assignment(members, session), "") for session in members.rows_by_current_session if session}
    try:
        counts = [path for path in adhoc_items.counts_folder().iterdir() if not path.name.startswith(".")]
    except OSError:
        counts = []
    for path in counts:
        member = None if members is None else members.rows_by_id.get(cast("staff.StaffId", path.name))
        if member is None and path.name in rows:
            # The count of a staff member is only under its staff ID.
            continue
        with suppress(OSError, ValueError):
            if count := adhoc_items.read_row(path):
                session = path.name if member is None else member.current_session
                label, role, _ = rows.get(session, ("unassigned", "unassigned", ""))
                rows[session] = (label, role, count)
    return rows


@dataclass(frozen=True)
class ActionFields:
    other_count: str
    waiting_rebuilds: str


def read_actions(*, remote: bool, members: staff.StaffSnapshot | None = None) -> ActionFields:
    """Read the For you fields, and start one rebuild comparison when it is due."""
    from scripts.lib import conf
    from scripts.statusline import rebuild_row

    config = conf.path("statusline")
    actions_count, waiting_rebuilds = "unavailable", ""
    refresh_due, deadline, whole = False, 0, False
    try:
        from scripts.review_links import for_you

        if remote:
            actions = for_you.console_status_line_actions()
        else:
            snapshot = for_you.read_for_status_line(config, include_reasons=True, members=members)
            actions = snapshot.status_line_actions()
            deadline = snapshot.comparison_deadline
            refresh_due = snapshot.comparison_refresh_due or 0 < deadline <= time.time()
            whole = not snapshot.unavailable
        waiting_rebuilds = actions.rebuild_text()
        actions_count = f"{actions.other_count}+" if actions.partial else str(actions.other_count)
    except Exception:
        # Keep the assignment rows when the action read fails.
        pass
    if not deadline:
        refresh_due = refresh_due or rebuild_row._read_cache(config, time.time).refresh_due  # pyright: ignore[reportPrivateUsage]
    if refresh_due:
        running = rebuild_row.start_refresh(config)
        # The count of the last comparison stays while one refresh makes the next comparison.
        if not remote and not (running and whole and 0 < deadline <= time.time()):
            actions_count = "unavailable"
    return ActionFields(actions_count, waiting_rebuilds)


def codex_accounts() -> dict[str, str]:
    """Give the account label of each Codex home."""
    homes = [home for home in sorted(Path.home().glob(".codex*")) if home.is_dir()]
    if named := os.environ.get(CODEX_HOME_VARIABLE, ""):
        homes.append(Path(named))
    if not homes:
        return {}
    from scripts.whoami.agent_accounts import codex_home_role_label

    labels: dict[str, str] = {}
    for home in homes:
        with suppress(OSError, ValueError):
            labels[str(home)] = codex_home_role_label(home)
    return labels


def _made_since(target: Path, key: str, asked: float) -> bool:
    try:
        rows = cast(dict[str, object], json.loads(target.read_text(encoding="utf-8")))
        made = rows["at"]
        return rows["key"] == key and isinstance(made, float) and asked <= made <= time.time()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def make_shared_rows(target: Path, key: str, *, remote: bool) -> None:
    """Read all the sources once and publish the rows, unless another process did so after this call."""
    asked = time.time()
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(target.with_suffix(".lock")):
        if _made_since(target, key, asked):
            return
        at = time.time()
        members = read_staff(Path(os.environ["STAFF_FILE"]))
        actions = read_actions(remote=remote, members=members)
        rows = SharedRows(key=key, at=at, for_you=actions.other_count, rebuild=actions.waiting_rebuilds,
                          sessions=session_rows(members), codex_accounts=codex_accounts())
        atomic_file.atomic_sample(target, json.dumps(rows))
        for claim in target.parent.glob(CLAIM_NAMES):
            claim.unlink(missing_ok=True)


def main() -> None:
    _ = signal.alarm(READ_LIMIT_SECONDS)
    system = os.environ.get("STATUSLINE_SYSTEM") or os.uname().sysname
    make_shared_rows(Path(os.environ["STATUSLINE_SHARED_ROWS"]), os.environ["STATUSLINE_SHARED_KEY"],
                     remote=system == "Darwin")


if __name__ == "__main__":
    main()
