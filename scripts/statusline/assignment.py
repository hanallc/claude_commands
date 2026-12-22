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
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

from scripts.lib import atomic_file, file_lock
from scripts.production.development_roles import is_test_kind

if TYPE_CHECKING:
    from scripts.production import staff

# The Codex footer names its account home here.
CODEX_HOME_VARIABLE = "STATUSLINE_CODEX_HOME"
# A read that hangs ends after this time and releases the lock.
READ_LIMIT_SECONDS = 30
CLAIM_NAMES = "claim-*"


class SharedRows(TypedDict):
    """The fields of every session. Each session has its assignment, color role and review count."""

    key: str
    at: float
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


def refresh_comparison() -> None:
    """Start one comparison when the cache is due or expires during the read."""
    from scripts.lib import conf
    from scripts.statusline import rebuild_row

    config = conf.path(rebuild_row.DEFAULT_CONFIG)
    answer = rebuild_row.read_comparison_cache(config, time.time)
    if answer.refresh_due or 0 < answer.comparison_deadline <= time.time():
        _ = rebuild_row.start_refresh(config)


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


def make_shared_rows(target: Path, key: str) -> None:
    """Read all the sources once and publish the rows, unless another process did so after this call."""
    asked = time.time()
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(target.with_suffix(".lock")):
        if _made_since(target, key, asked):
            return
        at = time.time()
        members = read_staff(Path(os.environ["STAFF_FILE"]))
        # A comparison failure must leave the session rows available.
        with suppress(Exception):
            refresh_comparison()
        rows = SharedRows(key=key, at=at,
                          sessions=session_rows(members), codex_accounts=codex_accounts())
        atomic_file.atomic_sample(target, json.dumps(rows))
        for claim in target.parent.glob(CLAIM_NAMES):
            claim.unlink(missing_ok=True)


def main() -> None:
    _ = signal.alarm(READ_LIMIT_SECONDS)
    make_shared_rows(Path(os.environ["STATUSLINE_SHARED_ROWS"]), os.environ["STATUSLINE_SHARED_KEY"])


if __name__ == "__main__":
    main()
