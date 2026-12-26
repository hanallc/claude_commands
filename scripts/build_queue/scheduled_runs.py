"""Read user timers and serve selected logs for the Builds timeline."""

from __future__ import annotations

from base64 import b64encode
from collections import defaultdict
from collections.abc import Collection, Generator, Iterable, Iterator
from concurrent.futures import Future
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from functools import partial as bound
import json
from math import isfinite
import os
from pathlib import Path
import re
from selectors import DefaultSelector, EVENT_READ
import subprocess
import sys
from time import monotonic
from typing import Literal, NotRequired, TypedDict, cast
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from scripts.build_queue.scheduled_run_texts import TIMER_TEXT
from scripts.lib import background_read, conf, journal_files, machines
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.showrunner_state import state_root
from scripts.lib.user_zone import user_zone
from scripts.production import land_runs, staff, list_records

DAY_SECONDS = 24 * 60 * 60
HISTORY_SECONDS = 7 * DAY_SECONDS
MARK_COLUMNS = 1500
LOG_PATH = "/console/builds/scheduled-runs"
LOG_LINES = 40
MAX_LOG_LINE = 500
STARTED = "7d4958e842da4a758f6c1cdc7b36dcc5"
ACTIVATED = "39f53479d3a045ac8e11786248231fbf"
DEACTIVATED = "7ad2d189f7e94e70a38c781354912448"
FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
NIGHTLY = "claude-nightly.service"
INVOCATION_ID = re.compile(r"[0-9a-f]{32}")
NIGHTLY_RESULT_ID = re.compile(r"(?<![0-9A-Za-z_-])[0-9a-f]{24}(?![0-9A-Za-z_-])")
NIGHTLY_OUTPUT = r"(--- [A-Za-z0-9_./-]+\.py exit=[0-9-]+ ---|claude-nightly: (red|green)( \(exit [0-9]+\))?)"
TRANSIENT_TIMER_PREFIXES = ("producer-batch-", "director-group-")
# The page server refuses each name that starts with .review-link-, so no browser can read this file.
SAVED_HISTORY_NAME = ".review-link-timer-history.json"
# Change this number when the saved fields or the rules of add_boundaries change.
SAVED_HISTORY_VERSION = 1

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
    running: NotRequired[int]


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
    oneshot: bool
    active_invocation: str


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


def command_timeout() -> int:
    return conf.read_or_repository("memory_feed", missing_keys_from_repository=True).whole("report_refresh_seconds")


def command(*args: str, allow_no_matches: bool = False) -> str:
    environment = {**os.environ, "LC_ALL": "C"}
    if args[:2] == ("systemctl", "--user") and "XDG_RUNTIME_DIR" not in environment:
        environment["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    result = subprocess.run(args, capture_output=True, text=True, errors="replace", check=False, timeout=command_timeout(),
                            env=environment)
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


def unit_properties(properties: str, *units: str) -> dict[str, dict[str, str]]:
    output = command("systemctl", "--user", "show", "--no-pager", "--property=Id," + properties, "--", *units)
    result: dict[str, dict[str, str]] = {}
    for section in output.split("\n\n"):
        values = {key: value for key, sep, value in (line.partition("=") for line in section.splitlines()) if sep}
        if "Id" in values:
            result[values["Id"]] = values
    return result


def timer_rules(properties: dict[str, str]) -> list[str]:
    return [f"{match[1]}={match[2]}" for key in ("TimersCalendar", "TimersMonotonic")
            for match in re.finditer(r"(On\w+)=(.*?)\s+;\s+next_elapse=", properties.get(key, ""))]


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
              and (name := text(row, "unit")).endswith(".timer") and not name.startswith(TRANSIENT_TIMER_PREFIXES)}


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
    services = sorted({service for name in known if (service := text(timers[name], "activates")).endswith(".service")})
    properties = unit_properties("TimersCalendar,TimersMonotonic,Type,ActiveState,InvocationID", *known, *services)
    paths = path_conditions_by_service()
    hosts = {workstation.platform: workstation.alias for workstation in machines.workstations()}
    linux_host = hosts.get("linux", "Linux")
    mac_host = hosts.get("darwin", "Mac").capitalize()
    for name in known:
        service = text(timers[name], "activates")
        label, description = TIMER_TEXT[name]
        schedule = schedule_text(timer_rules(properties.get(name, {})), paths.get(service, ()), linux_host)
        service_properties = properties.get(service, {})
        active = service_properties.get("InvocationID", "") if service_properties.get("ActiveState") in (
            "activating", "active", "reloading", "deactivating") else ""
        result.known.append(Timer(name, service, schedule, unix_seconds(timers[name].get("next")), label,
                                  description.format(linux_host=linux_host, mac_host=mac_host),
                                  service_properties.get("Type") == "oneshot", active))
    return result


def journal_lines(*args: str) -> Generator[bytes]:
    timeout = command_timeout()
    end = monotonic() + timeout
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={**os.environ, "LC_ALL": "C"}) as child, DefaultSelector() as selector:
        assert child.stdout is not None and child.stderr is not None
        stdout, stderr = child.stdout.fileno(), child.stderr.fileno()
        _ = selector.register(stdout, EVENT_READ)
        _ = selector.register(stderr, EVENT_READ)
        partial = b""
        error = b""
        try:
            while selector.get_map():
                remaining = end - monotonic()
                if remaining <= 0 or not (ready := selector.select(remaining)):
                    raise subprocess.TimeoutExpired(args, timeout)
                for key, _events in ready:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        _ = selector.unregister(key.fd)
                    elif key.fd == stderr:
                        error += chunk[:max(0, MAX_LOG_LINE - len(error))]
                    else:
                        lines = (partial + chunk).split(b"\n")
                        partial = lines.pop()
                        yield from lines
            status = child.wait(timeout=max(0, end - monotonic()))
        finally:
            if child.returncode is None:
                child.kill()
        if status:
            raise subprocess.CalledProcessError(status, args, stderr=error)
        if partial:
            yield partial


def journal_command(fields: str, *args: str) -> tuple[str, ...]:
    return "journalctl", "--user", "--no-pager", "--output=json", "--output-fields=" + fields, *args


def journal_rows(fields: str, *args: str) -> Iterator[dict[str, object]]:
    output = command(*journal_command(fields, *args), allow_no_matches="--grep" in args)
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
            item = list_records.load(staff.StaffId(path.parent.parent.name), path.stem)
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
    running: int = 0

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
        marks: Marks = {"count": self.count, "failed": self.failed,
                        "marks": b64encode(self.bins).decode("ascii") if self.count else ""}
        if self.running:
            marks["running"] = self.running
        return marks


BOUNDARY_FIELDS = "USER_UNIT,USER_INVOCATION_ID,MESSAGE_ID"

type Invocations = dict[str, RunningInvocation | CompletedInvocation]


class ScheduledRuns:
    """Keep recent boundaries and read new records on each refresh."""

    def __init__(self) -> None:
        self.invocations: Invocations = {}
        self.read_at: float | None = None
        self.services: frozenset[str] = frozenset()
        self.oneshot: frozenset[str] = frozenset()
        self.did_full_read: bool = False

    def refresh_with_save(self, now: datetime, path: Path) -> Timeline:
        """Start from the saved history. Save again only after a full read of a service."""
        if self.read_at is None:
            self.load(path)
        timeline = self.refresh(now)
        if self.did_full_read:
            self.save(path)
        return timeline

    def refresh(self, now: datetime) -> Timeline:
        timers = read_timers(require_text=False)
        at = now.timestamp()
        cutoff = at - HISTORY_SECONDS
        services = frozenset(timer.service for timer in timers.known if timer.service.endswith(".service"))
        oneshot = frozenset(timer.service for timer in timers.known if timer.oneshot)
        retained = services & self.services
        if self.read_at is not None and (not cutoff <= self.read_at <= at
                                         or oneshot & retained != self.oneshot & retained):
            # New records cannot correct this history, so read all of it again.
            self.invocations, self.read_at, self.services = {}, None, frozenset()
            retained = frozenset[str]()
        new = services - retained
        if new:
            self.read_history(new, oneshot, cutoff, at)
        if retained and self.read_at is not None:
            # A record can become visible after a refresh that is later than its time.
            # A second read of a record changes nothing.
            since = max(cutoff, self.read_at - journal_files.CLOCK_STEP_SECONDS)
            self.read_new_history(retained, oneshot, since, at)
        self.read_at, self.services, self.oneshot, self.did_full_read = at, services, oneshot & services, bool(new)
        windows = {service: (MarkWindow(at - DAY_SECONDS, DAY_SECONDS, bytearray((MARK_COLUMNS + 3) // 4)),
                             MarkWindow(cutoff, HISTORY_SECONDS, bytearray((MARK_COLUMNS + 3) // 4)))
                   for service in {timer.service for timer in timers.known}}
        active = {timer.service: timer.active_invocation for timer in timers.known}
        expired: list[str] = []
        for identity, run in self.invocations.items():
            if run.start < cutoff or run.service not in services:
                expired.append(identity)
            elif isinstance(run, CompletedInvocation) and run.end <= at:
                day, week = windows[run.service]
                day.add(run)
                week.add(run)
            elif isinstance(run, RunningInvocation) and active[run.service] == identity:
                day, week = windows[run.service]
                day.running += day.since <= run.start <= at
                week.running += run.start <= at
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

    def read_history(self, services: Collection[str], oneshot: Collection[str], since: float, until: float) -> None:
        """Stream the boundaries from all journal files."""
        with closing(journal_lines(*boundary_command(services, since, until))) as lines:
            add_boundaries(self.invocations, lines, services, oneshot, since, until)

    def read_new_history(self, services: Collection[str], oneshot: Collection[str], since: float,
                         until: float) -> None:
        """Stream the boundaries at or after since from the journal files that can hold them.

        Each read fills its own copy of the invocations, so a failed read adds no boundary.
        """
        args = boundary_command(services, since, until)

        def read(files: list[str]) -> Invocations:
            invocations = self.invocations.copy()
            with closing(journal_lines(*args, *files)) as lines:
                add_boundaries(invocations, lines, services, oneshot, since, until)
            return invocations

        self.invocations = journal_files.read_since(since, read, owner=f"user-{os.getuid()}")

    def save(self, path: Path) -> None:
        """Save the history of the last good refresh. A failed write changes nothing."""
        if self.read_at is None:
            return
        # A failed refresh can leave runs of a service that has no full read.
        runs = [[identity, run.service, run.start, run.end, run.status] if isinstance(run, CompletedInvocation)
                else [identity, run.service, run.start]
                for identity, run in self.invocations.items() if run.service in self.services]
        content = json.dumps({"version": SAVED_HISTORY_VERSION, "history_seconds": HISTORY_SECONDS,
                              "read_at": self.read_at, "services": sorted(self.services), "oneshot": sorted(self.oneshot), "runs": runs},
                             separators=(",", ":"))
        try:
            write_text_atomic(path, content, new_file_mode=0o600)
        except OSError as error:
            print(f"The timer history is not saved: {error}", file=sys.stderr)

    def load(self, path: Path) -> None:
        """Use the saved history only if each value is good. If not, the next refresh does a full read.

        refresh compares read_at and the oneshot services with the present values.
        """
        try:
            saved = json_object(cast(object, json.loads(path.read_text(encoding="utf-8"))))
            version, read_at = saved.get("version"), saved.get("read_at")
            if type(version) is not int or version != SAVED_HISTORY_VERSION:
                raise ValueError("the version is different")
            if saved.get("history_seconds") != HISTORY_SECONDS:
                raise ValueError("the length of the history is different")
            if not isinstance(read_at, float):
                raise ValueError("the read time is not a number")
            services, oneshot = saved_services(saved.get("services")), saved_services(saved.get("oneshot"))
            invocations = saved_invocations(saved.get("runs"), services, read_at)
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as error:
            print(f"The saved timer history is not used: {error}", file=sys.stderr)
            return
        self.invocations, self.read_at, self.services, self.oneshot = invocations, read_at, services, oneshot


def saved_services(value: object) -> frozenset[str]:
    if not isinstance(value, list):
        raise ValueError("expected a list of services")
    services: set[str] = set()
    for service in cast(list[object], value):
        if not isinstance(service, str) or not service.endswith(".service"):
            raise ValueError("expected a service name")
        services.add(service)
    return frozenset(services)


def saved_invocations(value: object, services: Collection[str], read_at: float) -> Invocations:
    if not isinstance(value, list):
        raise ValueError("expected a list of runs")
    rows = cast(list[object], value)
    # The runs of one service share one name string.
    names = {service: service for service in services}
    invocations: Invocations = {}
    for row in rows:
        match row:
            case [str(identity), str(name), float(start)]:
                end = start
                run = RunningInvocation(names.get(name, ""), start)
            case [str(identity), str(name), float(start), float(end), str(status)] if status in ("passed", "failed"):
                run = CompletedInvocation(names.get(name, ""), start, end, "failed" if status == "failed" else "passed")
            case _:
                raise ValueError("a run has a wrong form")
        if (INVOCATION_ID.fullmatch(identity) is None or not run.service or not isfinite(start)
                or not start <= end <= read_at):
            raise ValueError("a run has a bad value")
        invocations[identity] = run
    if len(invocations) != len(rows):
        raise ValueError("two runs have the same identity")
    return invocations


def add_boundaries(invocations: Invocations, lines: Iterable[bytes], services: Collection[str],
                   oneshot: Collection[str], since: float, until: float) -> None:
    names = {service: service for service in services}
    for line in lines:
        if not line:
            continue
        row = json_object(cast(object, json.loads(line.decode("utf-8", errors="replace"))))
        kind = text(row, "MESSAGE_ID")
        service = names.get(text(row, "USER_UNIT"))
        identity = text(row, "USER_INVOCATION_ID")
        at = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
        if (at is None or not since <= at <= until or service is None
                or INVOCATION_ID.fullmatch(identity) is None):
            continue
        if kind == STARTED or (service not in oneshot and kind == ACTIVATED):
            _ = invocations.setdefault(identity, RunningInvocation(service, at))
        elif (kind in (ACTIVATED if service in oneshot else DEACTIVATED, FAILED)
              and isinstance(run := invocations.get(identity), RunningInvocation)
              and run.service == service and run.start <= at):
            invocations[identity] = CompletedInvocation(service, run.start, at,
                                                        "failed" if kind == FAILED else "passed")


def start_refresh(reader: ScheduledRuns, now: datetime, saved_history: Path) -> Future[Timeline]:
    """Read journal history without delaying the live memory feed."""
    return background_read.start(bound(reader.refresh_with_save, now, saved_history), "scheduled-runs-refresh")


def boundary_command(services: Collection[str], since: float, until: float) -> tuple[str, ...]:
    return journal_command(BOUNDARY_FIELDS, "--since", journal_time(round(since * 1_000_000)),
                           "--until", journal_time(round(until * 1_000_000)),
                           *(f"USER_UNIT={service}" for service in sorted(services)),
                           f"MESSAGE_ID={STARTED}", f"MESSAGE_ID={ACTIVATED}",
                           f"MESSAGE_ID={DEACTIVATED}", f"MESSAGE_ID={FAILED}")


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
    oneshot = unit_properties("Type", service).get(service, {}).get("Type") == "oneshot"
    passed = ACTIVATED if oneshot else DEACTIVATED
    since = at - HISTORY_SECONDS * 1_000_000
    unit = f"USER_UNIT={service}"
    results: dict[str, tuple[int, RunStatus, str]] = {}
    for row in journal_rows(BOUNDARY_FIELDS + ",MESSAGE", "--reverse", f"--lines={limit}",
                            "--since", journal_time(since), "--until", journal_time(before),
                            unit, f"MESSAGE_ID={passed}", f"MESSAGE_ID={FAILED}"):
        identity, kind = text(row, "USER_INVOCATION_ID"), text(row, "MESSAGE_ID")
        end = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
        if (end is not None and since <= round(end * 1_000_000) <= before and kind in (passed, FAILED)
                and text(row, "USER_UNIT") == service and INVOCATION_ID.fullmatch(identity)):
            results[identity] = round(end * 1_000_000), "passed" if kind == passed else "failed", text(row, "MESSAGE")
    if not results:
        return {"runs": [], "before": None}

    starts: dict[str, tuple[float, str]] = {}
    start_ids = (STARTED,) if oneshot else (STARTED, ACTIVATED)
    for row in journal_rows(BOUNDARY_FIELDS + ",MESSAGE", "--since", journal_time(since), unit,
                            *(f"MESSAGE_ID={kind}" for kind in start_ids),
                            *(f"USER_INVOCATION_ID={identity}" for identity in results)):
        identity = text(row, "USER_INVOCATION_ID")
        start = unix_seconds(row.get("__REALTIME_TIMESTAMP"))
        if (start is not None and identity in results and text(row, "MESSAGE_ID") in start_ids
                and text(row, "USER_UNIT") == service and since / 1_000_000 <= start <= results[identity][0] / 1_000_000):
            _ = starts.setdefault(identity, (start, text(row, "MESSAGE")))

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
