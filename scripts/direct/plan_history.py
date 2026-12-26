"""Read durable plan phases, run history and progress-based ETA projections."""

from __future__ import annotations

from scripts.direct import pass_record as pass_recorder

import fcntl
import json
import re
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict, cast

from scripts.production import staff
from scripts.berth.work_order import MARKDOWN_FENCE_PATTERN as MARKDOWN_FENCE_PATTERN, PHASE_ID as PHASE_ID
from scripts.lib import conf, unit_runs
from scripts.production import session_staff  # noqa: E402
from scripts.agents import remote  # noqa: E402
from scripts.direct.recorder_state import (  # noqa: E402
    STATE_FILENAME as STATE_FILENAME,
    run_events_path as run_events_path,
)


# How far the percentage beside an ETA is assumed to be off when no calibration
# history has an opinion. Ten points is the width the recorded phase estimates
# have shown; a run with enough matching samples replaces it with its own
# measured error, so this only ever governs the first runs of a fresh history.
DEFAULT_PERCENT_SPREAD = 10.0
# Match the phase ID before reading the title and status.
PHASE_HEADING_PATTERN = re.compile(
    rf"^(?P<hashes>#{{2,4}})[ \t]+Phase[ \t]+(?P<id>{PHASE_ID})\b(?!\.\d)(?P<rest>[^\n]*)$",
    re.MULTILINE,
)
PHASE_STATUS_DONE = {
    "done": True,
    "complete": True,
    "implemented": True,
    "built": True,
    "merged": True,
    "closed": True,
    "dropped": True,
    "replaced": True,
    "superseded": True,
    "folded": True,
    "absorbed": True,
    "moved": True,
    "todo": False,
    "open": False,
    "planned": False,
    "in progress": False,
    "not started": False,
    "stopped": False,
    "parked": False,
}
_STATUS_WORD = r"\w+(?:-\w+)*"
_STATUS_VALUE = rf"[ \t]*(?P<first>{_STATUS_WORD})(?:[ \t]+(?P<second>{_STATUS_WORD}))?"
PHASE_STATUS_PATTERN = re.compile(rf"·[ \t]*status:{_STATUS_VALUE}", re.IGNORECASE)
PHASE_BODY_STATUS_PATTERN = re.compile(
    rf"^[ \t]*(?:[-*][ \t]+)?\*\*Status:\*\*{_STATUS_VALUE}", re.IGNORECASE | re.MULTILINE,
)
SECTION_HEADING_PATTERN = re.compile(
    r"""
    ^[ ]{0,3}(?:
        (?P<hashes>\#{1,6})(?=[ \t]|$)
      | (?!>|[-+*](?:[ \t]|$)|\d{1,9}[.)](?:[ \t]|$)|`{3,}|~{3,})
        (?!(?:[-*_][ \t]*){3,}$)\S[^\n]*\n[ ]{0,3}(?:=+|-+)[ \t]*$
    )
    """,
    re.MULTILINE | re.VERBOSE,
)
# `### Phase 12 Review` is a section within a phase.
# A phase heading needs a status marker or a separator followed by a title.
PHASE_TITLE_SEPARATOR = re.compile(r"^[ \t]*(?:(?P<dash>[—–-])|:)[ \t]*")
PHASE_TITLE_PATTERN = re.compile(rf"{PHASE_TITLE_SEPARATOR.pattern}\S")


class PlanPhase(TypedDict):
    """One real phase heading, classified as the plan records it now."""

    id: str
    title: str
    done: bool
    waits_for: NotRequired[str]
    depends_on: NotRequired[tuple[str, ...]]


class UnknownPhaseStatus(NamedTuple):
    phase_id: str
    word: str


class PlanPhaseDetails(NamedTuple):
    phases: list[PlanPhase]
    duplicates: list[str]
    unknown_statuses: list[UnknownPhaseStatus]


class EtaBand(NamedTuple):
    """Remaining seconds and the earliest and latest plausible arrivals."""

    remaining: int
    earliest: int
    latest: int


class EtaProjectionUnavailable(NamedTuple):
    """The reported progress cannot support an ETA projection."""


class CompleteRunHistory(NamedTuple):
    """Every row of a run history was read."""

    events: list[dict[str, object]]


class IncompleteRunHistory(NamedTuple):
    """The readable events cannot prove that an event is absent."""

    events: list[dict[str, object]]


@dataclass
class HistorySnapshot:
    """Share staff and run history reads within one report."""

    record: staff.StaffSnapshot
    histories: dict[Path, CompleteRunHistory | IncompleteRunHistory] = field(default_factory=dict)
    plans: dict[Path, PlanPhaseDetails] = field(default_factory=dict)

    @cached_property
    def starts(self) -> list[tuple[Path, dict[str, object]]]:
        return _run_starts()


class NoHistorySnapshot(NamedTuple):
    """Read history directly outside a report."""


_history_snapshot: ContextVar[HistorySnapshot | NoHistorySnapshot] = ContextVar(
    "history_snapshot", default=NoHistorySnapshot())


@contextmanager
def history_snapshot(record: staff.StaffSnapshot) -> Generator[None]:
    """Retain history reads until the report ends."""
    token = _history_snapshot.set(HistorySnapshot(record))
    try:
        yield
    finally:
        _history_snapshot.reset(token)


def staff_record() -> staff.StaffSnapshot:
    """Use the report's staff snapshot, or read staff for another caller."""
    snapshot = _history_snapshot.get()
    return snapshot.record if isinstance(snapshot, HistorySnapshot) else staff.snapshot()


def _read_run_history(path: Path) -> CompleteRunHistory | IncompleteRunHistory:
    try:
        with path.open(encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            lines = handle.read().splitlines()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (OSError, UnicodeError):
        return IncompleteRunHistory([])
    events: list[dict[str, object]] = []
    complete = True
    for line in lines:
        try:
            event = cast(object, json.loads(line))
        except (json.JSONDecodeError, RecursionError):
            event = None
        if not isinstance(event, dict):
            complete = False
            continue
        fields = cast(dict[str, object], event)
        kind = fields.get("event_type")
        if not isinstance(kind, str) or not kind or (
            kind == "phase_started"
            and not all(pass_recorder.string(fields.get(key)) for key in ("phase_id", "phase_instance_id"))
        ):
            complete = False
        events.append(fields)
    events = pass_recorder.without_voided_checkpoints(events)
    if complete and events and events[0].get("event_type") == "run_started":
        return CompleteRunHistory(events)
    return IncompleteRunHistory(events)


def read_run_history(path: Path) -> CompleteRunHistory | IncompleteRunHistory:
    """Read each run's history once within a report."""
    snapshot = _history_snapshot.get()
    if isinstance(snapshot, NoHistorySnapshot):
        return _read_run_history(path)
    if path not in snapshot.histories:
        snapshot.histories[path] = _read_run_history(path)
    return snapshot.histories[path]


def read_run_events(path: Path) -> list[dict[str, object]]:
    """Return the readable events for reports that can use partial history."""
    return read_run_history(path).events


def history_root() -> Path:
    return unit_runs.history_root()


def resolve_plan_path(working_dir: Path, value: str) -> Path:
    from scripts.worktree.worktree_records import resolve_saved_path

    path = Path(value).expanduser()
    candidate = path if path.is_absolute() else (working_dir / path).absolute()
    return resolve_saved_path(candidate).resolve()


def plan_member(plan_path: Path, *, resolver: session_staff.RowResolver | None = None) -> session_staff.MemberFound | session_staff.NoSuchMember:
    """Resolve the plan folder through the current staff worktree."""
    resolver = resolver if resolver is not None else session_staff.RowResolver(staff.snapshot())
    return resolver.member_by_folder(remote.local_machine(), plan_path.expanduser().resolve().parent)


def _fenced_ranges(text: str) -> list[range]:
    """Return the offsets of closed fences that start at column zero."""
    return [range(match.start(), match.end()) for match in MARKDOWN_FENCE_PATTERN.finditer(text)]


def _phase_section_end(text: str, start: int, end: int, level: int, fences: list[range]) -> int:
    """Find the next heading that closes a phase section."""
    for heading in SECTION_HEADING_PATTERN.finditer(text, start, end):
        hashes = heading["hashes"]
        # Underlined headings have level one or two.
        if (hashes is None or len(hashes) <= level) and not any(heading.start() in fence for fence in fences):
            return heading.start()
    return end


def _status_word(status: re.Match[str]) -> str:
    """Return the first status word or a known two-word status."""
    first = status["first"].casefold()
    second = status["second"]
    if second is not None:
        pair = f"{first} {second.casefold()}"
        if pair in PHASE_STATUS_DONE:
            return pair
    return first


def plan_phase_details(plan_path: Path) -> PlanPhaseDetails:
    """Read phase headings, status, and fields from a plan."""
    snapshot = _history_snapshot.get()
    if isinstance(snapshot, HistorySnapshot) and plan_path in snapshot.plans:
        return snapshot.plans[plan_path]
    details, _, _ = _parse_plan_phases(plan_path.read_text(encoding="utf-8"))
    if isinstance(snapshot, HistorySnapshot):
        snapshot.plans[plan_path] = details
    return details


def _parse_plan_phases(text: str) -> tuple[PlanPhaseDetails, dict[str, range], set[str]]:
    phases: list[PlanPhase] = []
    sections: dict[str, range] = {}
    no_status: set[str] = set()
    duplicates: list[str] = []
    unknown_statuses: list[UnknownPhaseStatus] = []
    fenced_ranges = _fenced_ranges(text)
    headings = [
        match for match in PHASE_HEADING_PATTERN.finditer(text)
        if not any(match.start() in fence for fence in fenced_ranges)
        and (PHASE_STATUS_PATTERN.search(match["rest"]) or PHASE_TITLE_PATTERN.match(match["rest"]))
    ]
    for index, match in enumerate(headings):
        rest = match.group("rest")
        status_match = PHASE_STATUS_PATTERN.search(rest)
        identifier = match.group("id")
        if identifier in sections:
            duplicates.append(identifier)
            continue
        title_text = rest if status_match is None else rest[: status_match.start()]
        separator = PHASE_TITLE_SEPARATOR.match(title_text)
        if separator is not None:
            title_text = title_text[separator.end():]
        title = re.sub(
            r"[ \t]+\((?:commit[ \t]+)?(?:`[0-9a-fA-F]{7,40}`|[0-9a-fA-F]{7,40})\)[ \t]*$",
            "",
            title_text,
        ).strip()
        next_phase = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        section_end = _phase_section_end(text, match.end(), next_phase, len(match["hashes"]), fenced_ranges)
        sections[identifier] = range(match.start(), section_end)
        if status_match is None:
            status_match = next((
                body_status for body_status in PHASE_BODY_STATUS_PATTERN.finditer(text, match.end(), section_end)
                if not any(body_status.start() in fence for fence in fenced_ranges)
            ), None)
        if status_match is None:
            no_status.add(identifier)
            # An as-built heading has a dash and no recorded status.
            done = separator is not None and separator["dash"] is not None
        else:
            word = _status_word(status_match)
            done = PHASE_STATUS_DONE.get(word, False)
            if word not in PHASE_STATUS_DONE:
                unknown_statuses.append(UnknownPhaseStatus(identifier, word))
        phase = PlanPhase(id=identifier, title=title, done=done)
        section = text[match.end():next_phase]
        waits = re.search(r"(?im)^[ \t]*(?:[-*][ \t]+)?\*\*Waits for:\*\*[ \t]*(.+)$", section)
        depends = re.search(r"(?im)^[ \t]*(?:[-*][ \t]+)?\*\*Depends on:\*\*[ \t]*(.+)$", section)
        if waits:
            phase["waits_for"] = waits.group(1).strip()
        if depends:
            phase["depends_on"] = tuple(re.findall(rf"(?<![\w.]){PHASE_ID}\b(?!\.\d)", depends.group(1)))
        phases.append(phase)
    return PlanPhaseDetails(phases, duplicates, unknown_statuses), sections, no_status


class OwnerMovePhases(NamedTuple):
    phases: list[PlanPhase]
    open_sections: dict[str, str]
    no_status: set[str]


def owner_move_phases(text: str) -> OwnerMovePhases:
    """Keep phases without a status open for the owner move."""
    details, sections, no_status = _parse_plan_phases(text)
    open_sections: dict[str, str] = {}
    for phase in details.phases:
        identifier = phase["id"]
        if identifier in no_status:
            phase["done"] = False
        if not phase["done"]:
            section = sections[identifier]
            open_sections[identifier] = text[section.start:section.stop]
    return OwnerMovePhases(details.phases, open_sections, no_status)


def pending_phase_sections(text: str) -> dict[str, str]:
    """Return the original text of each pending phase section."""
    details, sections, _ = _parse_plan_phases(text)
    pending: dict[str, str] = {}
    for phase in details.phases:
        if not phase["done"]:
            section = sections[phase["id"]]
            pending[phase["id"]] = text[section.start:section.stop]
    return pending


def plan_phases(plan_path: Path) -> list[PlanPhase]:
    """Return the plan's unique phase headings in document order."""
    return plan_phase_details(plan_path).phases


def run_started_event(path: Path) -> dict[str, object] | None:
    try:
        with path.open(encoding="utf-8") as handle:
            first_line = handle.readline()
    except (OSError, UnicodeError):
        return None
    try:
        parsed = cast(object, json.loads(first_line))
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    event = cast(dict[str, object], parsed)
    if event.get("event_type") != "run_started":
        return None
    return event


def _run_starts() -> list[tuple[Path, dict[str, object]]]:
    try:
        paths = list((history_root() / "runs").glob("*.jsonl"))
    except OSError:
        return []
    return [(path, event) for path in paths if (event := run_started_event(path)) is not None]


def run_starts() -> list[tuple[Path, dict[str, object]]]:
    """Read run headers once within a report."""
    snapshot = _history_snapshot.get()
    return snapshot.starts if isinstance(snapshot, HistorySnapshot) else _run_starts()


def plan_runs(plan_path: Path, *,
              record: staff.StaffSnapshot | None = None) -> list[Path]:
    """Return this plan's durable run files, oldest first."""
    target = resolve_plan_path(Path.cwd(), str(plan_path))
    starts = run_starts()
    if record is None:
        record = (staff_record() if any(event.get(unit_runs.OWNER_FIELD) or event.get("main_agent") or event.get("owner_session") for _, event in starts)
                  else staff.StaffSnapshot(()))
    matches: list[tuple[float, str, Path]] = []
    for path, event in starts:
        owner = unit_runs.recorded_run_owner(event, record)
        fields = dict(event)
        if isinstance(owner, staff.StaffRow):
            pass_recorder.staff_paths(fields, owner)
        working_dir = fields.get("working_dir")
        plan_doc = fields.get("plan_doc")
        if not isinstance(working_dir, str) or not isinstance(plan_doc, str):
            continue
        if not working_dir or not plan_doc:
            continue
        if resolve_plan_path(Path(working_dir), plan_doc) != target:
            continue
        started_at = 0.0
        for value in (event.get("run_started_at"), event.get("timestamp_epoch")):
            if isinstance(value, int | float) and not isinstance(value, bool):
                started_at = float(value)
                break
        matches.append((started_at, path.name, path))
    return [path for _, _, path in sorted(matches)]


def eta_seconds(percent: int, elapsed: int) -> int | None:
    """Project the time left by extending the rate the clock has run so far.

    Percent over elapsed is the only rate both scopes share. For the project the
    percent comes from the plan's phase counts, so this is exactly "mean time per
    phase so far, times the phases left"; for the phase it inherits whatever
    accuracy the reporter's estimate has and claims nothing more. Both are read
    off the number the same line displays, capped value included, so the estimate
    never contradicts the percentage sitting beside it.
    """
    if percent <= 0 or percent >= 100 or elapsed <= 0:
        return None
    return int(elapsed * (100 - percent) / percent)


def eta_band_seconds(
    percent: int, elapsed: int, spread: float
) -> EtaBand | EtaProjectionUnavailable:
    """Return the projected remaining seconds and its optimistic/pessimistic band."""
    eta = eta_seconds(percent, elapsed)
    if eta is None:
        return EtaProjectionUnavailable()
    try:
        rate_factor = conf.read("direct").number("plan_history.max_rate_factor")
    except conf.Unusable:
        return EtaProjectionUnavailable()
    optimistic = min(99.0, percent * rate_factor, percent + max(0.0, spread))
    pessimistic = max(1.0, percent / rate_factor, percent - max(0.0, spread))
    low = int(elapsed * (100.0 - optimistic) / optimistic)
    high = int(elapsed * (100.0 - pessimistic) / pessimistic)
    return EtaBand(remaining=eta, earliest=low, latest=high)


def percent_spread(calibration: dict[str, object] | None) -> float:
    """How far off the percentage has actually run, when history can say.

    A calibration that cleared its sample floor has measured this reporter's
    error around this percentage against phases that finished, which beats any
    constant. Below the floor the measurement is noise wearing a number, so the
    default stands.
    """
    if calibration is None or calibration.get("apply_suggestion") is not True:
        return DEFAULT_PERCENT_SPREAD
    measured = calibration.get("median_raw_absolute_error_percentage_points")
    if not isinstance(measured, int | float):
        return DEFAULT_PERCENT_SPREAD
    return max(1.0, float(measured))

