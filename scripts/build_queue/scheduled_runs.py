"""Read user timers and serve selected logs for the Builds timeline."""

from __future__ import annotations

from base64 import b64encode
from collections import defaultdict
from collections.abc import Collection, Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
import json
import os
import re
import subprocess
import sys
from threading import Thread
from typing import Literal, NotRequired, TypedDict, cast
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from scripts.build_queue.scheduled_run_texts import TIMER_TEXT
from scripts.lib import machines
from scripts.lib.showrunner_state import state_root
from scripts.lib.user_zone import user_zone
from scripts.production import land_runs, staff, the_list

DAY_SECONDS = 24 * 60 * 60
HISTORY_SECONDS = 7 * DAY_SECONDS
MARK_COLUMNS = 1500
LOG_PATH = "/console/builds/scheduled-runs"
LOG_LINES = 40
MAX_LOG_LINE = 500
STARTED = "7d4958e842da4a758f6c1cdc7b36dcc5"
PASSED = "39f53479d3a045ac8e11786248231fbf"
FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
NIGHTLY = "claude-nightly.service"
INVOCATION_ID = re.compile(r"[0-9a-f]{32}")
NIGHTLY_RESULT_ID = re.compile(r"(?<![0-9A-Za-z_-])[0-9a-f]{24}(?![0-9A-Za-z_-])")
NIGHTLY_OUTPUT = r"(--- [A-Za-z0-9_./-]+\.py exit=[0-9-]+ ---|claude-nightly: (red|green)( \(exit [0-9]+\))?)"

type RunStatus = Literal["passed", "failed"]


class RunMark(TypedDict):
    id: str
    start: float
    end: float
    status: RunStatus


class Marks(TypedDict):
    count: int
    failed: int
    marks: str


class JobRow(TypedDict):
    timer: str
    name: str
    description: str
    schedule: str
    next_run: float | None
    day: Marks
    week: Marks


class Timeline(TypedDict):
    read_at: float
    zone: str
    jobs: list[JobRow]
    error: NotRequired[str]


class TimelineUnavailable(TypedDict):
    error: str


class RunLog(RunMark):
    lines: list[str]
    assigned_unit: str | None
    assigned_at: float | None
    fixed_at: float | None


class LogPage(TypedDict):
    runs: list[RunLog]
    before: int | None


class InvalidLogPage(ValueError):
    """The request does not identify a page of logs for a known timer."""


@dataclass(frozen=True)
class Timer:
    name: str
    service: str
    schedule: str
    next_run: float | None
    label: str
    description: str


@dataclass(frozen=True, slots=True)
class RunningInvocation:
    service: str
    start: float


@dataclass(frozen=True, slots=True)
class CompletedInvocation:
    service: str
    start: float
    end: float
    status: RunStatus


@dataclass(frozen=True)
class Timers:
    known: list[Timer]
    missing: list[str]

    def diagnostic(self) -> str:
        return "Scheduled runs needs timer text for " + ", ".join(self.missing)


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


def schedule_text(rules: Collection[str], path_conditions: Collection[str], linux_host: str) -> str:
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
    schedule = (", ".join(descriptions) if descriptions else "Schedule unavailable") + f" on {linux_host}"
    if path_conditions:
        if all(condition in ("PathChanged", "PathModified") for condition in path_conditions):
            schedule += ", and when its watched files change"
        else:
            schedule += ", and when a watched path meets its trigger condition"
    return schedule


def timer_inventory() -> dict[str, dict[str, object]]:
    output = command("systemctl", "--user", "list-timers", "--all", "--output=json", "--no-pager")
    rows = cast(object, json.loads(output))
    if not isinstance(rows, list):
        raise ValueError("expected a systemd timer list")
    return {name: row for value in cast(list[object], rows) if (row := json_object(value))
              and (name := text(row, "unit")).endswith(".timer") and not name.startswith("producer-batch-")}


def path_conditions_by_service() -> dict[str, set[str]]:
    output = command("systemctl", "--user", "list-paths", "--output=json", "--no-pager")
    rows = cast(object, json.loads(output))
    if not isinstance(rows, list):
        raise ValueError("expected a systemd path list")
    conditions: defaultdict[str, set[str]] = defaultdict(set)
    for value in cast(list[object], rows):
        row = json_object(value)
        service = text(row, "activates")
        if service.endswith(".service") and text(row, "unit").endswith(".path"):
            conditions[service].add(text(row, "condition"))
    return conditions


def read_timers(*, require_text: bool = True) -> Timers:
    timers = timer_inventory()
    known = [name for name in TIMER_TEXT if name in timers]
    result = Timers([], sorted(timers.keys() - TIMER_TEXT.keys()))
    if require_text and result.missing:
        raise ValueError(result.diagnostic())
    if not known:
        return result
    properties = timer_properties(command("systemctl", "--user", "show", "--no-pager",
                                          "--property=Id,TimersCalendar,TimersMonotonic", "--", *known))
    paths = path_conditions_by_service()
    hosts = {workstation.platform: workstation.alias for workstation in machines.workstations()}
    linux_host = hosts.get("linux", "Linux")
    mac_host = hosts.get("darwin", "Mac").capitalize()
    for name in known:
        service = text(timers[name], "activates")
        label, description = TIMER_TEXT[name]
        schedule = schedule_text(properties.get(name, ()), paths.get(service, ()), linux_host)
        result.known.append(Timer(name, service, schedule, unix_seconds(timers[name].get("next")), label,
                                  description.format(linux_host=linux_host, mac_host=mac_host)))
    return result


def journal_rows(fields: str, *args: str) -> Iterator[dict[str, object]]:
    output = command("journalctl", "--user", "--no-pager", "--output=json",
                     "--output-fields=" + fields, *args, allow_no_matches="--grep" in args)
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


@dataclass
class MarkWindow:
    since: float
    span: int
    bins: bytearray
    count: int = 0
    failed: int = 0

    def add(self, run: CompletedInvocation) -> None:
        if run.start < self.since:
            return
        failed = run.status == "failed"
        width = min(30, max(5 if failed else 2, round((run.end - run.start) / self.span * MARK_COLUMNS)))
        left = min(MARK_COLUMNS - width, int((run.start - self.since) / self.span * MARK_COLUMNS))
        for column in range(left, left + width):
            byte, bit = divmod(column, 4)
            self.bins[byte] |= (2 if failed else 1) << (bit * 2)
        self.count += 1
        self.failed += failed

    def marks(self) -> Marks:
        return {"count": self.count, "failed": self.failed,
                "marks": b64encode(self.bins).decode("ascii") if self.count else ""}


BOUNDARY_FIELDS = "USER_UNIT,USER_INVOCATION_ID,MESSAGE_ID"


class ScheduledRuns:
    """Keep recent boundaries and read new records on each refresh."""

    def __init__(self) -> None:
        self.invocations: dict[str, RunningInvocation | CompletedInvocation] = {}
        self.read_at: float | None = None
        self.services: frozenset[str] = frozenset()

    def refresh(self, now: datetime) -> Timeline:
        timers = read_timers(require_text=False)
        at = now.timestamp()
        cutoff = at - HISTORY_SECONDS
        services = frozenset(timer.service for timer in timers.known if timer.service.endswith(".service"))
        since = cutoff if self.read_at is None or self.services != services else max(cutoff, self.read_at - 2)
        if services:
            self.read_history(services, since, at)
        self.read_at, self.services = at, services
        windows = {service: (MarkWindow(at - DAY_SECONDS, DAY_SECONDS, bytearray((MARK_COLUMNS + 3) // 4)),
                             MarkWindow(cutoff, HISTORY_SECONDS, bytearray((MARK_COLUMNS + 3) // 4)))
                   for service in {timer.service for timer in timers.known}}
        expired: list[str] = []
        for identity, run in self.invocations.items():
            if run.start < cutoff or run.service not in services:
                expired.append(identity)
            elif isinstance(run, CompletedInvocation) and run.end <= at:
                day, week = windows[run.service]
                day.add(run)
                week.add(run)
        for identity in expired:
            del self.invocations[identity]

        jobs: list[JobRow] = []
        for timer in timers.known:
            day, week = windows[timer.service]
            jobs.append({"timer": timer.name, "name": timer.label, "description": timer.description,
                         "schedule": timer.schedule, "next_run": timer.next_run,
                         "day": day.marks(), "week": week.marks()})
        timeline: Timeline = {"read_at": at, "zone": str(user_zone()), "jobs": jobs}
        if timers.missing:
            timeline["error"] = timers.diagnostic()
        return timeline

    def read_history(self, services: Collection[str], since: float, until: float) -> None:
        units = [f"USER_UNIT={service}" for service in sorted(services)]
        for row in journal_rows(BOUNDARY_FIELDS, "--since", f"@{int(since)}", *units,
                                f"MESSAGE_ID={STARTED}", f"MESSAGE_ID={PASSED}", f"MESSAGE_ID={FAILED}"):
            kind, service, identity = (text(row, key) for key in ("MESSAGE_ID", "USER_UNIT", "USER_INVOCATION_ID"))
            at = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
            if (at is None or not since <= at <= until or service not in services
                    or INVOCATION_ID.fullmatch(identity) is None):
                continue
            if kind == STARTED:
                _ = self.invocations.setdefault(identity, RunningInvocation(service, at))
            elif (kind in (PASSED, FAILED) and isinstance(run := self.invocations.get(identity), RunningInvocation)
                  and run.service == service and run.start <= at):
                self.invocations[identity] = CompletedInvocation(service, run.start, at,
                                                                 "passed" if kind == PASSED else "failed")


def report_timeline(reader: ScheduledRuns, now: datetime) -> Timeline | TimelineUnavailable:
    try:
        return reader.refresh(now)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Scheduled runs: {error}", file=sys.stderr)
        return {"error": "Scheduled runs are unavailable."}


def start_refresh(reader: ScheduledRuns, now: datetime) -> Future[Timeline | TimelineUnavailable]:
    """Read journal history without delaying the live memory feed."""
    result: Future[Timeline | TimelineUnavailable] = Future()

    def refresh() -> None:
        try:
            result.set_result(report_timeline(reader, now))
        except Exception as error:
            result.set_exception(error)

    Thread(target=refresh, name="scheduled-runs-refresh", daemon=True).start()
    return result


def journal_time(microseconds: int) -> str:
    seconds, micros = divmod(microseconds, 1_000_000)
    return f"@{seconds}.{micros:06d}"


def service_output(service: str, identity: str, start: float, end: float, zone: ZoneInfo,
                   *filter_args: str) -> list[str]:
    lines: list[tuple[float, str]] = []
    for row in journal_rows("_SYSTEMD_USER_UNIT,_SYSTEMD_INVOCATION_ID,MESSAGE", f"--lines={LOG_LINES}",
                            "--since", journal_time(round(start * 1_000_000)),
                            "--until", journal_time(round(end * 1_000_000)), *filter_args,
                            f"_SYSTEMD_USER_UNIT={service}", f"_SYSTEMD_INVOCATION_ID={identity}"):
        at = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
        message = text(row, "MESSAGE")
        if (at is not None and start <= at <= end and message and text(row, "_SYSTEMD_USER_UNIT") == service
                and text(row, "_SYSTEMD_INVOCATION_ID") == identity):
            lines.append((at, message[:MAX_LOG_LINE]))
    return [log_text(at, message, zone) for at, message in sorted(lines, key=lambda line: line[0])]


def read_log_page(timer: str, at: int, before: int, limit: int) -> LogPage:
    timer_row = timer_inventory().get(timer)
    if timer_row is None:
        raise InvalidLogPage("Unknown scheduled timer.")
    service = text(timer_row, "activates")
    if not service.endswith(".service"):
        return {"runs": [], "before": None}
    since = at - HISTORY_SECONDS * 1_000_000
    unit = f"USER_UNIT={service}"
    results: dict[str, tuple[int, RunStatus, str]] = {}
    for row in journal_rows(BOUNDARY_FIELDS + ",MESSAGE", "--reverse", f"--lines={limit}",
                            "--since", journal_time(since), "--until", journal_time(before),
                            unit, f"MESSAGE_ID={PASSED}", f"MESSAGE_ID={FAILED}"):
        identity, kind = text(row, "USER_INVOCATION_ID"), text(row, "MESSAGE_ID")
        end = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
        if (end is not None and since <= round(end * 1_000_000) <= before and kind in (PASSED, FAILED)
                and text(row, "USER_UNIT") == service and INVOCATION_ID.fullmatch(identity)):
            results[identity] = round(end * 1_000_000), "passed" if kind == PASSED else "failed", text(row, "MESSAGE")
    if not results:
        return {"runs": [], "before": None}

    starts: dict[str, tuple[float, str]] = {}
    for row in journal_rows(BOUNDARY_FIELDS + ",MESSAGE", "--since", journal_time(since), unit,
                            f"MESSAGE_ID={STARTED}", *(f"USER_INVOCATION_ID={identity}" for identity in results)):
        identity = text(row, "USER_INVOCATION_ID")
        start = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
        if (start is not None and identity in results and text(row, "MESSAGE_ID") == STARTED
                and text(row, "USER_UNIT") == service and since / 1_000_000 <= start <= results[identity][0] / 1_000_000):
            starts[identity] = start, text(row, "MESSAGE")

    red = read_nightly_red(since / 1_000_000, at / 1_000_000) if (
        service == NIGHTLY and any(status == "failed" for _, status, _ in results.values())) else []
    closed = read_fix_times(red)
    members = staff.local_snapshot() if any(record.unit for record in red) else None
    zone = user_zone()
    logs: list[RunLog] = []
    for identity, (time, status, end_message) in results.items():
        if identity not in starts:
            continue
        start, start_message = starts[identity]
        end = time / 1_000_000
        output = (service_output(service, identity, start, end, zone, "--grep", f"^{NIGHTLY_OUTPUT}$")
                  if service == NIGHTLY else [])
        if not output:
            output = service_output(service, identity, start, end, zone)
        lines = [log_text(start, start_message, zone), *output, log_text(end, end_message, zone)]
        result: RunLog = {"id": identity, "start": start, "end": end, "status": status, "lines": lines,
                          "assigned_unit": None, "assigned_at": None, "fixed_at": None}
        if status == "failed":
            matches = [record for record in red if start <= record.finished <= end]
            if len(matches) == 1:
                record = matches[0]
                member = members.by_id(staff.StaffId(record.unit)) if members is not None else None
                if member is not None and members is not None:
                    result["assigned_unit"] = members.qualified_name(member)
                result["assigned_at"] = record.assigned
                result["fixed_at"] = closed.get(record.id)
        logs.append(result)
    cursor = min(time for time, _, _ in results.values()) - 1
    return {"runs": logs, "before": cursor if len(results) == limit and cursor >= since else None}


def log_page(query: str, now: datetime) -> LogPage:
    try:
        fields = parse_qs(query, keep_blank_values=True, max_num_fields=4, strict_parsing=True)
    except ValueError as error:
        raise InvalidLogPage("Expected one timer and one page of scheduled runs.") from error
    if set(fields) != {"timer", "at", "before", "limit"} or any(len(values) != 1 for values in fields.values()):
        raise InvalidLogPage("Expected one timer and one page of scheduled runs.")
    timer = fields["timer"][0]
    if timer not in TIMER_TEXT:
        raise InvalidLogPage("Unknown scheduled timer.")
    numbers = [fields[key][0] for key in ("at", "before", "limit")]
    if any(re.fullmatch(r"[0-9]{1,17}", number) is None for number in numbers):
        raise InvalidLogPage("Invalid scheduled run log page.")
    at, before, limit = map(int, numbers)
    wall = now.timestamp() * 1_000_000
    if (not 1 <= limit <= 10 or not 0 <= wall - at <= HISTORY_SECONDS * 1_000_000
            or not at - HISTORY_SECONDS * 1_000_000 <= before <= at):
        raise InvalidLogPage("Invalid scheduled run log page.")
    return read_log_page(timer, at, before, limit)
