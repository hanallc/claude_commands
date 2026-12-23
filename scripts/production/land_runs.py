"""Records of the checkpoint lands that run now, and the result of each land.

`merge_checkpoint.py` writes one record while it holds a production's merge lock, and removes it at exit.
A record whose process ended is not a running land; the next read removes it.
It also adds one result row for each checkpoint it lands or stops.
The units board reads the records to tell a running checkpoint from a queued one, and the results to say how a land ended.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from collections.abc import Collection, Generator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from scripts.build_queue.scope_activity import environment_values
from scripts.build_targets import target_config
from scripts.lib import conf, file_lock, process_lineage
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_start import Started, Unreadable, process_start
from scripts.production import staff

# The results file keeps only this many newest rows.
KEPT_RESULTS = 300
DEFAULT_STATE_DIR = "~/.local/state/gate"


class LandRecord(TypedDict):
    """A running land; owners[i] is the "unit phase" of commits[i]. An older record has no owners."""

    pid: int
    start: str
    commits: list[str]
    owners: NotRequired[list[str]]
    destination: NotRequired[str]
    group_id: NotRequired[str]
    # The urgent claim that this land runs, and whether its push has started.
    claim_id: NotRequired[str]
    pushing: NotRequired[bool]


class LandResult(TypedDict):
    commit: str
    production: str
    unit: str
    phase: str
    landed: bool
    step: str
    state: str
    detail: str
    time: str
    group_id: NotRequired[str]


def default_state_dir() -> Path:
    """Return the default gate state folder."""
    return Path(DEFAULT_STATE_DIR).expanduser()


def state_dir() -> Path:
    """Return the selected gate state folder."""
    selected = os.environ.get("GATE_STATE_DIR")
    return default_state_dir() if selected is None else Path(selected).expanduser()


def lands_dir() -> Path:
    return state_dir() / "lands"


def results_path() -> Path:
    return state_dir() / "land_results.jsonl"


@contextmanager
def landing(commits: Sequence[str], owners: Sequence[str] = (), *, group_id: str = "",
            destination: str = "", claim_id: str = "") -> Generator[None]:
    """Record the commits of this land, and the "unit phase" that owns each, while the caller runs it."""
    identity = process_start(os.getpid())
    if not isinstance(identity, Started):
        yield
        return
    path = lands_dir() / f"{os.getpid()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record: LandRecord = {"pid": os.getpid(), "start": identity.start, "commits": list(commits), "owners": list(owners)}
    if destination:
        record["destination"] = destination
    if group_id:
        record["group_id"] = group_id
    if claim_id:
        record["claim_id"] = claim_id
    write_text_atomic(path, json.dumps(record) + "\n")
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def _read_land(path: Path) -> LandRecord | None:
    try:
        parsed = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    row = cast(dict[str, object], parsed)
    pid, start = row.get("pid"), row.get("start")
    commits, owners = row.get("commits"), row.get("owners", [])
    if (type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start
            or not isinstance(row.get("group_id", ""), str) or not isinstance(row.get("destination", ""), str)
            or not isinstance(row.get("claim_id", ""), str) or not isinstance(row.get("pushing", False), bool)
            or not isinstance(commits, list) or not isinstance(owners, list)):
        return None
    if (all(isinstance(commit, str) for commit in cast(list[object], commits))
            and all(isinstance(owner, str) for owner in cast(list[object], owners))):
        return cast(LandRecord, cast(object, row))
    return None


STAFF_ROWS_COMMAND = "~/.claude/scripts/lib/py ~/.claude/scripts/production/staff.py show --live"


def merge_unit(registry: conf.ConfigRead | None = None,
               members: staff.StaffSnapshot | None = None) -> staff.StaffRow | None:
    """Resolve lanes.exempt_unit, a staff ID or a unique exact name, to its staff row.

    Give None when the value is unset or the machine has no staff file, such as an AWS gate host: no unit runs there.
    Raise target_config.ConfigError when no single row matches or the staff file exists and is unreadable.
    """
    value = target_config.lane_exempt_staff(registry)
    if not value:
        return None
    setting = f"{conf.path('build_targets')}: {target_config.LANE_EXEMPT_UNIT_KEY}={value!r}"
    try:
        members = staff.local_snapshot() if members is None else members
    except staff.StaffAbsent:
        return None
    except staff.StaffUnreadable as error:
        raise target_config.ConfigError(
            f"{setting}: cannot read the staff file ({error}). Run `{STAFF_ROWS_COMMAND}` to show the rows.") from error
    row = members.resolve_member_reference(value)
    if row is staff.UnresolvedStaffName.AMBIGUOUS:
        raise target_config.ConfigError(
            f"{setting}: more than one staff row has this name. Run `{STAFF_ROWS_COMMAND}` to show the rows.")
    if row is staff.UnresolvedStaffName.UNLISTED:
        raise target_config.ConfigError(
            f"{setting}: no staff row has this ID or name. Run `{STAFF_ROWS_COMMAND}` to show the rows.")
    return row


def merge_staff_id(members: staff.StaffSnapshot | None = None) -> staff.StaffId | None:
    """Read the merge unit whose lands mark landing tests; give None when lanes.exempt_unit is unset."""
    row = merge_unit(members=members)
    return row.id if row is not None else None


@dataclass(frozen=True)
class NoMergeLand:
    """The lineage has no verified land of the merge unit."""


def session_staff_chain(members: staff.StaffSnapshot, session: str) -> Iterator[staff.StaffRow]:
    """Find a session and its staff parents."""
    if not session:
        return
    member = members.by_current_session(session)
    seen: set[staff.StaffId] = set()
    while member is not None and member.id not in seen:
        seen.add(member.id)
        yield member
        member = members.parent_of(member)


def merge_land(proc: Path, lineage: frozenset[process_lineage.ProcessIdentity]
               ) -> process_lineage.ProcessIdentity | NoMergeLand:
    """Find the live land in the caller lineage and check its session in staff.

    A bad lanes.exempt_unit gives NoMergeLand here; read_memory_config refuses it to the admission pass and the gate.
    """
    folder = lands_dir()
    for ancestor in sorted(lineage, key=lambda item: (int(item.start_time), item.pid), reverse=True):
        record = _read_land(folder / f"{ancestor.pid}.json")
        if record is None or (record["pid"], record["start"]) != (ancestor.pid, ancestor.start_time):
            continue
        values = environment_values(proc / str(ancestor.pid) / "environ", ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"))
        session = values.get("CLAUDE_CODE_SESSION_ID") or values.get("CODEX_THREAD_ID", "")
        if not session or process_lineage.process_start_time(ancestor.pid, proc) != ancestor.start_time:
            return NoMergeLand()
        try:
            members = staff.local_snapshot()
        except staff.StaffUnreadable:
            return NoMergeLand()
        try:
            merge = merge_staff_id(members)
        except target_config.ConfigError:
            return NoMergeLand()
        if merge is not None and any(member.id == merge for member in session_staff_chain(members, session)):
            return ancestor
        return NoMergeLand()
    return NoMergeLand()



def running_land_records(*, clean: bool = False) -> tuple[LandRecord, ...]:
    """Read records of the land processes that still run."""
    records: list[LandRecord] = []
    try:
        paths = sorted(lands_dir().glob("*.json"))
    except (OSError, RuntimeError, ValueError):
        return ()
    for path in paths:
        record = _read_land(path)
        if record is None:
            continue
        owner = process_start(record["pid"])
        if owner == Started(record["start"]):
            records.append(record)
        elif clean and not isinstance(owner, Unreadable):
            path.unlink(missing_ok=True)
    return tuple(records)


def running_lands(*, destination: str = "") -> dict[str, str]:
    """Read the commits and owners of live lands. Remove the records of lands that ended."""
    commits: dict[str, str] = {}
    for record in running_land_records(clean=True):
        if destination and record.get("destination") != destination:
            continue
        owners = record.get("owners", [])
        commits.update((commit, owners[index] if index < len(owners) else "")
                       for index, commit in enumerate(record["commits"]))
    return commits


def update_landing(commits: Sequence[str], owners: Sequence[str], *, group_id: str = "") -> None:
    """Save the resolved rows and group ID in the caller's active land record."""
    path = lands_dir() / f"{os.getpid()}.json"
    try:
        record = cast(LandRecord, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return
    record["commits"] = list(commits)
    record["owners"] = list(owners)
    if group_id:
        record["group_id"] = group_id
    write_text_atomic(path, json.dumps(record) + "\n")


def own_claim() -> str:
    """The urgent claim that this process runs, or no text."""
    record = _read_land(lands_dir() / f"{os.getpid()}.json")
    return record.get("claim_id", "") if record is not None else ""


def note_push() -> None:
    """Save in the caller's land record that its push starts."""
    path = lands_dir() / f"{os.getpid()}.json"
    if (record := _read_land(path)) is not None:
        record["pushing"] = True
        write_text_atomic(path, json.dumps(record) + "\n")


def holds(running: Collection[str], commit: str) -> bool:
    """True when a running land names this commit; a land can name a short hash."""
    return any(commit.startswith(listed) or listed.startswith(commit) for listed in running if listed and commit)


def record_result(*, commit: str, production: str, unit: str, phase: str,
                  landed: bool, step: str = "", state: str = "", detail: str = "", group_id: str = "") -> None:
    """Add the result of one checkpoint land, and keep only the newest rows."""
    row: LandResult = {"commit": commit, "production": production, "unit": unit, "phase": phase, "landed": landed,
                       "step": step, "state": state, "detail": detail,
                       "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if group_id:
        row["group_id"] = group_id
    path = results_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_name(path.name + ".lock")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        lines = [*lines, json.dumps(row)][-KEPT_RESULTS:]
        write_text_atomic(path, "\n".join(lines) + "\n")


def last_results() -> dict[str, LandResult]:
    """Read the newest timed result for each commit. Use an untimed result as a fallback."""
    results: dict[str, LandResult] = {}
    try:
        lines = results_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return results
    for line in lines:
        try:
            row = cast(LandResult, json.loads(line))
            commit, time = cast(object, row["commit"]), cast(object, row["time"])
        except (ValueError, KeyError, TypeError):
            continue
        if not isinstance(commit, str) or not commit:
            continue
        try:
            _ = datetime.fromisoformat(time if isinstance(time, str) else "")
        except ValueError:
            if commit in results:
                continue
            row["time"] = ""
        if not isinstance(cast(object, row.get("group_id", "")), str):
            _ = row.pop("group_id")
        results[commit] = row
    return results


def result_for(results: dict[str, LandResult], commit: str) -> LandResult | None:
    """The newest result whose commit names this commit; a result can name a short hash."""
    found = [row for listed, row in results.items() if holds(frozenset({listed}), commit)]
    return max(found, key=lambda row: row["time"]) if found else None
