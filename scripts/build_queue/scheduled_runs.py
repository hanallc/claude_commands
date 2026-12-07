"""Read user timers and publish log excerpts for the Builds timeline."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Thread
from typing import Literal, TypedDict, cast
from zoneinfo import ZoneInfo

from scripts.build_queue.scheduled_run_texts import TIMER_TEXT
from scripts.lib.atomic_file import write_locked_atomic
from scripts.lib.showrunner_state import state_root
from scripts.lib.user_zone import user_zone
from scripts.production import land_runs, staff, the_list

HISTORY_SECONDS = 7 * 24 * 60 * 60
LOG_DIRECTORY = "scheduled-runs"
STARTED = "7d4958e842da4a758f6c1cdc7b36dcc5"
PASSED = "39f53479d3a045ac8e11786248231fbf"
FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
NIGHTLY = "claude-nightly.service"
INVOCATION_ID = re.compile(r"[0-9a-f]{32}")
NIGHTLY_RESULT_ID = re.compile(r"(?<![0-9A-Za-z_-])[0-9a-f]{24}(?![0-9A-Za-z_-])")
NIGHTLY_OUTPUT = r"(--- [A-Za-z0-9_./-]+\.py exit=[0-9-]+ ---|claude-nightly: (red|green)( \(exit [0-9]+\))?)"
WINDOW_GRACE_SECONDS = 3600

type RunStatus = Literal["passed", "failed"]


class RunMark(TypedDict):
    id: str
    start: float
    end: float
    status: RunStatus


class JobRow(TypedDict):
    timer: str
    name: str
    description: str
    schedule: str
    next_run: float | None
    runs: list[RunMark]


class Timeline(TypedDict):
    read_at: float
    zone: str
    jobs: list[JobRow]


class TimelineUnavailable(TypedDict):
    error: str


class RunLog(TypedDict):
    lines: list[str]
    assigned_unit: str | None
    assigned_at: float | None
    fixed_at: float | None


@dataclass(frozen=True)
class Timer:
    name: str
    service: str
    schedule: str
    next_run: float | None


@dataclass
class Invocation:
    service: str
    start: float
    lines: list[str] = field(default_factory=list)
    end: float | None = None
    status: RunStatus = "passed"
    nightly_lines: list[tuple[float, str]] = field(default_factory=list)


def command(*args: str, allow_no_matches: bool = False) -> str:
    result = subprocess.run(args, capture_output=True, text=True, errors="replace", check=False,
                            timeout=45, env={**os.environ, "LC_ALL": "C"})
    if not (allow_no_matches and result.returncode == 1 and not result.stderr and not result.stdout):
        result.check_returncode()
    return result.stdout


def json_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def text(row: dict[str, object], key: str) -> str:
    value = row.get(key)
    return value if isinstance(value, str) else ""


def unix_seconds(value: object) -> float | None:
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if type(value) is int and 0 < value < 10**17:
        return value / 1_000_000
    return None


def timer_properties(output: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    name = ""
    for line in output.splitlines():
        key, _, value = line.partition("=")
        if key == "Id":
            name = value
        elif name and key in ("TimersCalendar", "TimersMonotonic"):
            for match in re.finditer(r"(On\w+)=(.*?)\s+;\s+next_elapse=", value):
                result.setdefault(name, []).append(f"{match[1]}={match[2]}")
    return result


def schedule_text(rules: Collection[str]) -> str:
    descriptions: list[str] = []
    for rule in rules:
        key, _, value = rule.partition("=")
        if key == "OnCalendar":
            calendar = re.fullmatch(r"(?:([A-Za-z.,]+) )?\*-\*-\* (\d\d:\d\d)(?::00)?(?: (.+))?", value)
            descriptions.append(f"{calendar[1] or 'Daily'} at {calendar[2]}"
                                + (f" {calendar[3]}" if calendar[3] else "") if calendar else value)
        elif key in ("OnUnitActiveUSec", "OnUnitInactiveUSec"):
            boundary = "end" if key == "OnUnitInactiveUSec" else "start"
            descriptions.append(f"Every {value} from the {boundary} of the last run")
        elif key in ("OnStartupUSec", "OnBootUSec", "OnActiveUSec"):
            event = {"OnStartupUSec": "login", "OnBootUSec": "boot", "OnActiveUSec": "timer activation"}[key]
            descriptions.append(f"{value} after {event}")
    return (", ".join(descriptions) if descriptions else "Schedule unavailable") + " on natedev"


def read_timers() -> list[Timer]:
    output = command("systemctl", "--user", "list-timers", "--all", "--output=json", "--no-pager")
    rows = cast(object, json.loads(output))
    if not isinstance(rows, list):
        raise ValueError("expected a systemd timer list")
    timers = {name: row for value in cast(list[object], rows) if (row := json_object(value))
              and (name := text(row, "unit")).endswith(".timer") and not name.startswith("producer-batch-")}
    missing = sorted(timers.keys() - TIMER_TEXT.keys())
    if missing:
        raise ValueError("Scheduled runs needs timer text for " + ", ".join(missing))
    if not timers:
        return []
    properties = timer_properties(command("systemctl", "--user", "show", "--no-pager",
                                          "--property=Id,TimersCalendar,TimersMonotonic", "--", *timers))
    return [Timer(name, text(timers[name], "activates"), schedule_text(properties.get(name, ())),
                  unix_seconds(timers[name].get("next"))) for name in TIMER_TEXT if name in timers]


def journal_rows(*args: str) -> Iterator[dict[str, object]]:
    output = command("journalctl", "--user", "--no-pager", "--output=json",
                     "--output-fields=USER_UNIT,USER_INVOCATION_ID,_SYSTEMD_INVOCATION_ID,MESSAGE_ID,MESSAGE", *args,
                     allow_no_matches="--grep" in args)
    for line in output.splitlines():
        if line:
            yield json_object(cast(object, json.loads(line)))


def iso_seconds(value: str) -> float | None:
    if value:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is not None:
            return moment.timestamp()
    return None


@dataclass(frozen=True)
class NightlyRed:
    id: str
    finished: float
    unit: str
    assigned: float | None


def read_nightly_red(since: float, until: float) -> list[NightlyRed]:
    rows: list[NightlyRed] = []
    for path in (land_runs.state_dir() / "nightly-red").glob("*.json"):
        if NIGHTLY_RESULT_ID.fullmatch(path.stem) is None:
            continue
        try:
            if path.stat().st_mtime < since:
                continue
            record = json_object(cast(object, json.loads(path.read_text())))
            if text(record, "branch") != "main":
                continue
            finished = iso_seconds(text(record, "finished"))
            assignment = json_object(record.get("assignment", {}))
            if finished is not None and since <= finished <= until:
                rows.append(NightlyRed(path.stem, finished, text(assignment, "unit"),
                                       iso_seconds(text(assignment, "at"))))
        except (OSError, ValueError, OverflowError):
            continue
    return rows


def read_fix_times(records: Collection[NightlyRed]) -> dict[str, float]:
    if not records:
        return {}
    wanted = {record.id: record.finished for record in records}
    oldest = min(wanted.values())
    found: defaultdict[str, set[float]] = defaultdict(set)
    for path in state_root().glob("*/list/L*.md"):
        try:
            if path.stat().st_mtime < oldest:
                continue
            matches = wanted.keys() & set(NIGHTLY_RESULT_ID.findall(path.read_text()))
            if not matches:
                continue
            item = the_list.load(staff.StaffId(path.parent.parent.name), path.stem)
            if isinstance(item.closed, datetime):
                closed = item.closed.timestamp()
                for identity in matches:
                    if closed >= wanted[identity]:
                        found[identity].add(closed)
        except (OSError, ValueError):
            continue
    return {identity: time for identity, values in found.items() if len(values) == 1 for time in values}


def log_text(at: float, message: str, zone: ZoneInfo) -> str:
    return f"{datetime.fromtimestamp(at, zone):%H:%M:%S}  {message}"


class ScheduledRuns:
    """Keep recent invocations and read only the new journal records on each refresh."""

    def __init__(self) -> None:
        self.invocations: dict[str, Invocation] = {}
        self.published: dict[str, RunLog] = {}
        self.read_at: float | None = None
        self.services: frozenset[str] = frozenset()

    def refresh(self, output_folder: Path, now: datetime) -> Timeline:
        timers = read_timers()
        at = now.timestamp()
        cutoff = at - HISTORY_SECONDS
        services = frozenset(timer.service for timer in timers if timer.service.endswith(".service"))
        since = cutoff if self.read_at is None or self.services != services else max(cutoff, self.read_at - 2)
        zone = user_zone()
        if services:
            self.read_history(services, since, at, zone)
        folder = output_folder / LOG_DIRECTORY
        if self.read_at is None:
            self.remove_old_logs(folder, cutoff)
        self.publish_logs(folder, cutoff, at, zone)
        self.read_at, self.services = at, services
        by_service: defaultdict[str, list[RunMark]] = defaultdict(list)
        for identity, run in self.invocations.items():
            if run.end is not None and run.start >= cutoff:
                by_service[run.service].append({"id": identity, "start": run.start, "end": run.end, "status": run.status})
        jobs: list[JobRow] = []
        for timer in timers:
            name, description = TIMER_TEXT[timer.name]
            jobs.append({"timer": timer.name, "name": name, "description": description,
                         "schedule": timer.schedule, "next_run": timer.next_run,
                         "runs": sorted(by_service[timer.service], key=lambda run: run["start"], reverse=True)})
        return {"read_at": at, "zone": str(zone), "jobs": jobs}

    def read_history(self, services: Collection[str], since: float, until: float, zone: ZoneInfo) -> None:
        units = [word for service in sorted(services) for word in ("-u", service)]
        for row in journal_rows("--since", f"@{int(since)}", *units,
                                f"MESSAGE_ID={STARTED}", f"MESSAGE_ID={PASSED}", f"MESSAGE_ID={FAILED}"):
            kind, service, identity = (text(row, key) for key in ("MESSAGE_ID", "USER_UNIT", "USER_INVOCATION_ID"))
            at = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
            if (at is None or not since <= at <= until or service not in services
                    or INVOCATION_ID.fullmatch(identity) is None):
                continue
            if kind == STARTED:
                _ = self.invocations.setdefault(identity, Invocation(service, at, [log_text(at, text(row, "MESSAGE"), zone)]))
            elif (kind in (PASSED, FAILED) and (run := self.invocations.get(identity)) is not None
                  and run.service == service and run.start <= at and run.end is None):
                run.end, run.status = at, "passed" if kind == PASSED else "failed"
                run.lines.append(log_text(at, text(row, "MESSAGE"), zone))
        if NIGHTLY in services:
            self.read_nightly_output(since, until)

    def read_nightly_output(self, since: float, until: float) -> None:
        for row in journal_rows("--since", f"@{int(since)}", "-u", NIGHTLY, "--grep", f"^{NIGHTLY_OUTPUT}$"):
            run = self.invocations.get(text(row, "_SYSTEMD_INVOCATION_ID"))
            at = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
            message = text(row, "MESSAGE")
            if (run is not None and run.service == NIGHTLY and at is not None
                    and since <= at <= until and re.fullmatch(NIGHTLY_OUTPUT, message)):
                detail = (at, message)
                if detail not in run.nightly_lines:
                    run.nightly_lines.append(detail)
                    del run.nightly_lines[:-40]

    def publish_logs(self, folder: Path, cutoff: float, at: float, zone: ZoneInfo) -> None:
        for identity, run in list(self.invocations.items()):
            if (run.end if run.end is not None else run.start) < cutoff - WINDOW_GRACE_SECONDS:
                _ = self.invocations.pop(identity)
                _ = self.published.pop(identity, None)
                (folder / f"{identity}.json").unlink(missing_ok=True)
        red = read_nightly_red(cutoff, at) if any(run.service == NIGHTLY and run.status == "failed"
                                                for run in self.invocations.values()) else []
        closed = read_fix_times(red)
        members = staff.local_snapshot() if any(record.unit for record in red) else None
        for identity, run in self.invocations.items():
            if run.end is None:
                continue
            if identity in self.published and (run.service != NIGHTLY or run.status != "failed"):
                continue
            result: RunLog = {"lines": run.lines, "assigned_unit": None, "assigned_at": None, "fixed_at": None}
            if run.nightly_lines:
                result["lines"] = [*run.lines[:1], *(log_text(time, message, zone) for time, message in run.nightly_lines),
                                   *run.lines[1:]]
            if run.service == NIGHTLY and run.status == "failed":
                matches = [record for record in red if run.start <= record.finished <= run.end]
                if len(matches) == 1:
                    record = matches[0]
                    member = members.by_id(staff.StaffId(record.unit)) if members is not None else None
                    result["assigned_unit"] = members.qualified_name(member) if member is not None and members is not None else None
                    result["assigned_at"] = record.assigned
                    result["fixed_at"] = closed.get(record.id)
            if self.published.get(identity) != result:
                write_locked_atomic(folder / f"{identity}.json", json.dumps(result, separators=(",", ":")), mode=0o644)
                self.published[identity] = result

    @staticmethod
    def remove_old_logs(folder: Path, cutoff: float) -> None:
        for path in folder.glob("*.json"):
            if INVOCATION_ID.fullmatch(path.stem) and path.stat().st_mtime < cutoff - WINDOW_GRACE_SECONDS:
                path.unlink(missing_ok=True)


def report_timeline(reader: ScheduledRuns, output_folder: Path, now: datetime) -> Timeline | TimelineUnavailable:
    try:
        return reader.refresh(output_folder, now)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Scheduled runs: {error}", file=sys.stderr)
        return {"error": "Scheduled runs are unavailable."}


def start_refresh(reader: ScheduledRuns, output_folder: Path, now: datetime) -> Future[Timeline | TimelineUnavailable]:
    """Read journal history without delaying the live memory feed."""
    result: Future[Timeline | TimelineUnavailable] = Future()

    def refresh() -> None:
        try:
            result.set_result(report_timeline(reader, output_folder, now))
        except Exception as error:
            result.set_exception(error)

    Thread(target=refresh, name="scheduled-runs-refresh", daemon=True).start()
    return result
