"""Records of the checkpoint lands that run now, and the result of each land.

`merge_checkpoint.py` writes one record while it holds a production's merge lock, and removes it at exit.
A record whose process ended is not a running land; the next read removes it.
It also adds one result row for each checkpoint it lands or stops.
The units board reads the records to tell a running checkpoint from a queued one, and the results to say how a land ended.
"""
from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timezone
from collections.abc import Collection, Generator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from getopt import GetoptError, getopt
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from scripts.build_queue.scope_activity import environment_values
from scripts.lib import file_lock, process_lineage
from scripts.lib.process_stat import PROC_ROOT
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_start import Started, Unreadable, process_start
from scripts.production import staff


# The results file keeps only this many newest rows.
KEPT_RESULTS = 300
DEFAULT_STATE_DIR = "~/.local/state/gate"
NATEMERGE_STAFF_ID = staff.StaffId("506b6872-03cb-4a1a-9465-fbd9cf88975e")


class LandRecord(TypedDict):
    """A running land; owners[i] is the "unit phase" of commits[i]. An older record has no owners."""

    pid: int
    start: str
    commits: list[str]
    owners: NotRequired[list[str]]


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
def landing(commits: Sequence[str], owners: Sequence[str] = ()) -> Generator[None]:
    """Record the commits of this land, and the "unit phase" that owns each, while the caller runs it."""
    identity = process_start(os.getpid())
    if not isinstance(identity, Started):
        yield
        return
    path = lands_dir() / f"{os.getpid()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record: LandRecord = {"pid": os.getpid(), "start": identity.start, "commits": list(commits), "owners": list(owners)}
    write_text_atomic(path, json.dumps(record) + "\n")
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


@dataclass(frozen=True)
class NoLandRecord:
    """The path has no valid land record."""


def _read_land(path: Path) -> LandRecord | NoLandRecord:
    try:
        parsed = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        return NoLandRecord()
    if not isinstance(parsed, dict):
        return NoLandRecord()
    row = cast(dict[str, object], parsed)
    pid, start = row.get("pid"), row.get("start")
    commits, owners = row.get("commits"), row.get("owners", [])
    if (type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start
            or not isinstance(commits, list) or not isinstance(owners, list)):
        return NoLandRecord()
    if (all(isinstance(commit, str) for commit in cast(list[object], commits))
            and all(isinstance(owner, str) for owner in cast(list[object], owners))):
        return cast(LandRecord, cast(object, row))
    return NoLandRecord()


def _land_records() -> Iterator[tuple[Path, LandRecord]]:
    try:
        paths = sorted(lands_dir().glob("*.json"))
    except (OSError, RuntimeError, ValueError):
        return
    for path in paths:
        record = _read_land(path)
        if not isinstance(record, NoLandRecord):
            yield path, record


@dataclass(frozen=True)
class NoNatemergeLand:
    """The lineage has no verified natemerge land."""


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


def natemerge_land(proc: Path, lineage: frozenset[process_lineage.ProcessIdentity]
                  ) -> process_lineage.ProcessIdentity | NoNatemergeLand:
    """Find the live land in the caller lineage and check its session in staff."""
    folder = lands_dir()
    for ancestor in sorted(lineage, key=lambda item: (int(item.start_time), item.pid), reverse=True):
        record = _read_land(folder / f"{ancestor.pid}.json")
        if isinstance(record, NoLandRecord) or (record["pid"], record["start"]) != (ancestor.pid, ancestor.start_time):
            continue
        values = environment_values(proc / str(ancestor.pid) / "environ", ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"))
        session = values.get("CLAUDE_CODE_SESSION_ID") or values.get("CODEX_THREAD_ID", "")
        if not session or process_lineage.process_start_time(ancestor.pid, proc) != ancestor.start_time:
            return NoNatemergeLand()
        try:
            members = staff.local_snapshot()
        except staff.StaffUnreadable:
            return NoNatemergeLand()
        if any(member.id == NATEMERGE_STAFF_ID for member in session_staff_chain(members, session)):
            return ancestor
        return NoNatemergeLand()
    return NoNatemergeLand()


def current_natemerge_land() -> process_lineage.ProcessIdentity | NoNatemergeLand:
    """Find a live natemerge land in this process's lineage."""
    proc = PROC_ROOT
    pid = os.getpid()
    lineage = process_lineage.read_caller_lineage(proc, pid, process_lineage.process_start_time(pid, proc))
    if isinstance(lineage, process_lineage.ConfirmedCallerLineage):
        return natemerge_land(proc, lineage.processes)
    return NoNatemergeLand()


def running_lands() -> dict[str, str]:
    """Return the commits and owners of live lands. Remove the records of lands that ended."""
    commits: dict[str, str] = {}
    for path, record in _land_records():
        owner = process_start(record["pid"])
        if owner == Started(record["start"]):
            owners = record.get("owners", [])
            commits.update((commit, owners[index] if index < len(owners) else "")
                           for index, commit in enumerate(record["commits"]))
        elif not isinstance(owner, Unreadable):
            path.unlink(missing_ok=True)
    return commits


def update_landing(commits: Sequence[str], owners: Sequence[str]) -> None:
    """Replace the rows in the caller's active land record."""
    path = lands_dir() / f"{os.getpid()}.json"
    try:
        record = cast(LandRecord, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return
    record["commits"] = list(commits)
    record["owners"] = list(owners)
    write_text_atomic(path, json.dumps(record) + "\n")


def holds(running: Collection[str], commit: str) -> bool:
    """True when a running land names this commit; a land can name a short hash."""
    return any(commit.startswith(listed) or listed.startswith(commit) for listed in running if listed and commit)


def record_result(*, commit: str, production: str, unit: str, phase: str,
                  landed: bool, step: str = "", state: str = "", detail: str = "") -> None:
    """Add the result of one checkpoint land, and keep only the newest rows."""
    row: LandResult = {"commit": commit, "production": production, "unit": unit, "phase": phase, "landed": landed,
                       "step": step, "state": state, "detail": detail,
                       "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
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
    """The newest result of each commit; a bad row is not a result."""
    results: dict[str, LandResult] = {}
    try:
        lines = results_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return results
    for line in lines:
        try:
            row = cast(LandResult, json.loads(line))
            commit = cast(object, row["commit"])
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(commit, str) and commit:
            results[commit] = row
    return results


def result_for(results: dict[str, LandResult], commit: str) -> LandResult | None:
    """The newest result whose commit names this commit; a result can name a short hash."""
    found = [row for listed, row in results.items() if holds(frozenset({listed}), commit)]
    return max(found, key=lambda row: row["time"]) if found else None


def _landing_wait_since(value: str) -> float:
    try:
        since = float(value)
    except ValueError:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError("a date requires a UTC offset")
        since = parsed.timestamp()
    if not math.isfinite(since):
        raise ValueError("the time must be finite")
    return since


def landing_wait_since_argument(arguments: Sequence[str]) -> float:
    """Read the time filter for the landing wait report."""
    command = "memory_admit.py landing-waits"
    usage = f"usage: {command} [-h] --since SINCE"
    try:
        options, remaining = getopt(list(arguments), "h", ["help", "since="])
        if any(name in {"-h", "--help"} for name, _ in options):
            print(usage)
            print("\noptions:\n  -h, --help   show this help message and exit")
            print("  --since SINCE   Unix seconds or an ISO 8601 time with a UTC offset")
            raise SystemExit(0)
        if remaining:
            raise ValueError(f"unrecognized arguments: {' '.join(remaining)}")
        if not options:
            raise ValueError("the following arguments are required: --since")
        return _landing_wait_since(options[-1][1])
    except (GetoptError, ValueError) as error:
        print(usage, file=sys.stderr)
        print(f"{command}: error: {error}", file=sys.stderr)
        raise SystemExit(2) from error
