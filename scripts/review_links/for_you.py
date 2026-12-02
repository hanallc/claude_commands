"""Read user actions and rebuild requirements without changing either store."""
from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address
from pathlib import Path
from threading import Lock
from typing import Literal, cast

from scripts.for_you.action import ActionStore, UserAction
from scripts.direct import recorder_state
from scripts.lib import conf, tailscale
from scripts.production import staff
from scripts.rebuild import need
from scripts.statusline import rebuild_row


@dataclass(frozen=True)
class RebuildRequest:
    """One open rebuild request with its requester and reason."""

    machine: str
    reason: str
    requested_by: str
    concerns: str
    created_at: str
    waits: str
    requester_reference: str


@dataclass(frozen=True)
class ForYouRow:
    """One action card or one machine card with its open rebuild requests."""

    key: str
    kind: Literal["rebuild", "action"]
    title: str
    command: str
    machine: str
    cwd: str
    requested_by: str
    reason: str
    waits: str
    created_at: str
    status: Literal["open", "done", "withdrawn", "unknown"]
    completion: Literal["manual", "automatic"]
    evidence: str
    requests: tuple[RebuildRequest, ...] = ()
    updated_at: str = ""
    requester_reference: str = ""
    running_revision: str = ""


@dataclass(frozen=True)
class UnavailableSource:
    """A source failure and whether it leaves its count known."""

    source: str
    reason: str
    partial: bool = False


@dataclass(frozen=True)
class KnownOpenCount:
    """The complete number of open machine cards and agent actions."""

    value: int


class ForYouCountPart(StrEnum):
    ACTIONS = "actions"
    REBUILD_REQUESTS = "rebuild requests"
    REBUILD_COMPARISON = "rebuild comparison"


@dataclass(frozen=True)
class StaleOpenCount:
    """The count with one or more parts from an earlier complete read."""

    value: int
    kept_parts: tuple[ForYouCountPart, ...]


@dataclass(frozen=True)
class PartialOpenCount:
    """The count that includes readable records from an incomplete source."""

    value: int
    affected_parts: tuple[ForYouCountPart, ...]


@dataclass(frozen=True)
class UnavailableOpenCount:
    """At least one count part has no usable value."""


type ForYouOpenCount = KnownOpenCount | StaleOpenCount | PartialOpenCount | UnavailableOpenCount


@dataclass(frozen=True)
class CountFromRows:
    """Count the rows when the caller supplies an already assembled snapshot."""


@dataclass(frozen=True)
class CurrentCountPart[T]:
    """A count part from a complete read of its source."""

    value: T


@dataclass(frozen=True)
class KeptCountPart[T]:
    """A count part that uses an earlier observation."""

    value: T


@dataclass(frozen=True)
class ReadableCountPart[T]:
    """A count part that uses the available facts from an incomplete source."""

    value: T


@dataclass(frozen=True)
class MissingCountPart:
    """The current read failed and there is no earlier value."""


type AvailableCountPart[T] = CurrentCountPart[T] | KeptCountPart[T] | ReadableCountPart[T]
type CountPartRead[T] = AvailableCountPart[T] | MissingCountPart


def _open_count(actions: CountPartRead[int], requests: CountPartRead[frozenset[str]],
                compared: AvailableCountPart[set[str]]) -> ForYouOpenCount:
    if isinstance(actions, MissingCountPart) or isinstance(requests, MissingCountPart):
        return UnavailableOpenCount()
    value = actions.value + len(requests.value | compared.value)
    parts = ((ForYouCountPart.ACTIONS, actions), (ForYouCountPart.REBUILD_REQUESTS, requests),
             (ForYouCountPart.REBUILD_COMPARISON, compared))
    affected = tuple(part for part, result in parts if not isinstance(result, CurrentCountPart))
    if any(isinstance(result, ReadableCountPart) for _, result in parts):
        return PartialOpenCount(value, affected)
    return StaleOpenCount(value, affected) if affected else KnownOpenCount(value)


class OtherActionCountUnavailable(StrEnum):
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class StatusLineActions:
    """The waiting rebuilds and the count of other open actions."""

    rebuild_machines: tuple[str, ...] = ()
    other_count: int | OtherActionCountUnavailable = OtherActionCountUnavailable.UNAVAILABLE
    partial: bool = False
    rebuild_reasons: Mapping[str, str] = field(default_factory=dict[str, str])

    def rebuild_text(self) -> str:
        return rebuild_row.rebuild_names(self.rebuild_machines, self.rebuild_reasons)


@dataclass(frozen=True)
class ForYouSnapshot:
    """The rows, staff names, and source failures from one read."""

    rows: tuple[ForYouRow, ...]
    unavailable: tuple[UnavailableSource, ...]
    rebuild_machines: tuple[str, ...] = ()
    comparison_refresh_due: bool = False
    comparison_deadline: int = 0
    rebuild_reasons: Mapping[str, str] = field(default_factory=dict[str, str])
    count: ForYouOpenCount | CountFromRows = CountFromRows()
    members: staff.StaffSnapshot = staff.StaffSnapshot(())

    @property
    def open_count(self) -> ForYouOpenCount:
        if not isinstance(self.count, CountFromRows):
            return self.count
        value = sum(row.status == "open" for row in self.rows)
        if not self.unavailable:
            return KnownOpenCount(value)
        # Skipped records leave the readable rows countable; any other failure leaves no count.
        if all(source.partial for source in self.unavailable):
            return PartialOpenCount(value, (ForYouCountPart.ACTIONS,))
        return UnavailableOpenCount()

    def count_with_current_stores(self) -> KnownOpenCount | UnavailableOpenCount:
        """Return the count when the action and request stores supplied current counts."""
        count = self.open_count
        if isinstance(count, KnownOpenCount):
            return count
        comparison_only = (ForYouCountPart.REBUILD_COMPARISON,)
        if (isinstance(count, StaleOpenCount) and count.kept_parts == comparison_only
                or isinstance(count, PartialOpenCount) and count.affected_parts == comparison_only):
            return KnownOpenCount(count.value)
        return UnavailableOpenCount()

    def status_line_actions(self) -> StatusLineActions:
        if any(not source.partial for source in self.unavailable):
            return StatusLineActions(self.rebuild_machines, rebuild_reasons=self.rebuild_reasons)
        count = sum(row.kind == "action" and row.status == "open" for row in self.rows)
        return StatusLineActions(self.rebuild_machines, count, partial=bool(self.unavailable),
                                 rebuild_reasons=self.rebuild_reasons)


def _request(value: Mapping[str, object], names: Mapping[str, str], waiting_work: Callable[[str], str]) -> RebuildRequest:
    fields: dict[str, str] = {}
    for key in ("machine", "reason", "requested_by", "concerns", "created_at", "id", "nixos_commit"):
        item = value.get(key, "") if key == "reason" else value[key]
        if not isinstance(item, str):
            raise ValueError(f"{key}: expected text.")
        fields[key] = item
    if fields["machine"] not in ("natedev", "mac"):
        raise ValueError("Unknown rebuild machine.")
    created_at = need.request_time(fields["created_at"]).isoformat()
    requester = fields["requested_by"]
    concerns = fields["concerns"]
    return RebuildRequest(fields["machine"], fields["reason"].strip(), names.get(requester, requester),
                          names.get(concerns, concerns), created_at, waiting_work(concerns), requester)


def _watch_completed_requests(watch: need.SourceWatch) -> None:
    """Track archive changes for the cache without reading completed requests."""
    folder = need.needs_folder() / "done"
    watch.watch(folder)
    try:
        for path in folder.iterdir():
            if path.suffix == ".json":
                watch.watch(path)
    except FileNotFoundError:
        if not watch.verified_absence(folder):
            watch.mark_incomplete()
    except OSError:
        watch.mark_incomplete()


def action_row(record: UserAction, requester: str) -> ForYouRow:
    """Project one stored action for Review and the notifier."""
    return ForYouRow(record.key, "action", record.title, record.command, record.machine, record.cwd,
                     requester, record.reason, record.waits, record.created_at, record.status, record.completion,
                     record.evidence or record.withdraw_reason, updated_at=record.updated_at,
                     requester_reference=record.requested_by)


def action_source_paths() -> tuple[Path, Path, Path]:
    needs = need.needs_folder()
    return ActionStore().folder, needs, needs / "done"


def source_paths(config: Path | None = None) -> tuple[Path, ...]:
    """Watch the native action sources and the rebuild comparison."""
    config = conf.path(rebuild_row.DEFAULT_CONFIG) if config is None else config
    paths = (*action_source_paths(), config)
    try:
        cache = rebuild_row.cache_path(config)
        return (*paths, cache, rebuild_row.changes_path(cache))
    except (OSError, ValueError, KeyError):
        return paths


def _open_phase_ids(folder: Path, watch: need.SourceWatch | None) -> list[str]:
    if watch is None:
        return recorder_state.read_open_phase_ids(folder)
    path = folder / recorder_state.STATE_FILENAME
    watch.watch(path)
    try:
        return recorder_state.open_phase_ids(recorder_state.read_state(path))
    except FileNotFoundError:
        if not watch.verified_absence(path):
            raise
        return []


def status_rebuild_reasons(answer: rebuild_row.RebuildAnswer,
                           changes: Mapping[str, rebuild_row.ComparedChanges]) -> dict[str, str]:
    """Read short reasons from the needs and the matched comparison."""
    reasons: dict[str, str] = {}
    for summary in answer.needs:
        for record in reversed(summary.records):
            if words := rebuild_row.short_reason(record["reason"]):
                reasons[record["machine"]] = words
                break
    for machine in answer.compared:
        if machine not in reasons:
            reasons[machine] = rebuild_row.comparison_reason(
                changes.get(machine), configured_subject=answer.configured_subject, compact=True)
    return reasons


_actions_lock = Lock()
_confirmed_open_actions: dict[Path, int] = {}
_requests_lock = Lock()
_confirmed_requests: dict[Path, rebuild_row.OpenRebuildNeeds] = {}


def _read_actions(watch: need.SourceWatch | None, unavailable: list[UnavailableSource],
                  skipped_action: Callable[[Path, Exception], None] | None = None
                  ) -> tuple[tuple[UserAction, ...], CountPartRead[int]]:
    try:
        store = ActionStore()
    except (OSError, ValueError) as error:
        unavailable.append(UnavailableSource("actions", str(error)))
        return (), MissingCountPart()
    skipped: list[Path] = []

    def skip_action(path: Path, error: Exception) -> None:
        skipped.append(path)
        unavailable.append(UnavailableSource(f"action {path.name}", str(error), partial=True))
        if skipped_action is not None:
            skipped_action(path, error)

    with _actions_lock:
        folder = store.folder.absolute()
        try:
            if skipped_action is None:
                # A caller without a skip hook needs every action: one damaged file makes the store unavailable.
                records = store.list() if watch is None else store.list(watch=watch.watch)
            else:
                records = store.list(watch=watch.watch if watch is not None else None, skipped=skip_action)
        except (OSError, ValueError, RecursionError) as error:
            unavailable.append(UnavailableSource("actions", str(error)))
            if folder in _confirmed_open_actions:
                return (), KeptCountPart(_confirmed_open_actions[folder])
            return (), MissingCountPart()
        count = sum(record.status == "open" for record in records)
        if skipped:
            # A skipped action file can hold an open action, so the count is a partial count.
            return records, ReadableCountPart(count)
        _confirmed_open_actions[folder] = count
        return records, CurrentCountPart(count)


def _read_rebuild_requests(needs: rebuild_row.RebuildNeedsRead, names: Mapping[str, str],
                           waiting_work: Callable[[str], str], unavailable: list[UnavailableSource]
                           ) -> tuple[tuple[RebuildRequest, ...], CountPartRead[frozenset[str]], rebuild_row.OpenRebuildNeeds]:
    folder = need.needs_folder().absolute()
    if isinstance(needs, tuple):
        summaries = needs
    elif isinstance(needs, rebuild_row.PartialRebuildNeeds):
        unavailable.append(UnavailableSource("rebuild needs", needs.reason, partial=True))
        summaries = needs.summaries
    else:
        reason = (needs.reason if isinstance(needs, rebuild_row.RebuildNeedsUnavailable)
                  else "The open rebuild records have not been read.")
        unavailable.append(UnavailableSource("rebuild needs", reason))
        if folder not in _confirmed_requests:
            return (), MissingCountPart(), ()
        summaries = _confirmed_requests[folder]

    pending: list[RebuildRequest] = []
    invalid = False
    for summary in summaries:
        for record in summary.records:
            try:
                pending.append(_request(record, names, waiting_work))
            except (OSError, ValueError, KeyError, TypeError) as error:
                unavailable.append(UnavailableSource("rebuild needs", str(error), partial=True))
                invalid = True
    machines = frozenset(request.machine for request in pending)
    if invalid or isinstance(needs, rebuild_row.PartialRebuildNeeds):
        return tuple(pending), ReadableCountPart(machines), summaries
    if isinstance(needs, tuple):
        _confirmed_requests[folder] = needs
        return tuple(pending), CurrentCountPart(machines), summaries
    return tuple(pending), KeptCountPart(machines), summaries


def _compared_machines(answer: rebuild_row.RebuildAnswer) -> AvailableCountPart[set[str]]:
    """Count the machines that need a rebuild from the saved comparison."""
    comparisons = {machine: rebuild_row.machine_rebuild_need(answer, machine) for machine in rebuild_row.MACHINES}
    compared = {machine for machine, comparison in comparisons.items() if comparison.needed}
    evidence = {comparison.evidence for comparison in comparisons.values()}
    if rebuild_row.ComparisonEvidence.UNKNOWN in evidence:
        return ReadableCountPart(compared)
    if (answer.refresh_due or not isinstance(answer.expected, rebuild_row.ExpectedSystems)
            or rebuild_row.ComparisonEvidence.SAVED in evidence):
        return KeptCountPart(compared)
    return CurrentCountPart(compared)


def read(config: Path | None = None, *,
         rebuild: rebuild_row.RebuildAnswer | None = None, members: staff.StaffSnapshot | None = None,
         include_running_revision: bool = True, include_status_reasons: bool = False,
         watch: need.SourceWatch | None = None,
         skipped_action: Callable[[Path, Exception], None] | None = None) -> ForYouSnapshot:
    """Project both stores and the comparison cache without running a rebuild or a refresh."""
    config = conf.path(rebuild_row.DEFAULT_CONFIG) if config is None else config
    unavailable: list[UnavailableSource] = []
    names: dict[str, str] = {}
    members_by_reference: dict[str, staff.StaffRow] = {}
    try:
        if watch is not None and members is None:
            watch.watch(staff.record_path())
        members = staff.snapshot() if members is None else members
        for member in members.rows:
            names[str(member.id)] = member.name
            members_by_reference[str(member.id)] = member
            if member.current_session:
                names[member.current_session] = member.name
                members_by_reference[member.current_session] = member
    except (OSError, ValueError, RecursionError) as error:
        members = staff.StaffSnapshot(())
        unavailable.append(UnavailableSource("staff", str(error)))

    work_by_reference: dict[str, str] = {}

    def waiting_work(reference: str) -> str:
        if not reference:
            return "Not recorded"
        if reference in work_by_reference:
            return work_by_reference[reference]
        name, work = names.get(reference, reference), "Not recorded"
        member = members_by_reference.get(reference)
        if member is not None:
            holder = member
            if member.kind == "worker" and isinstance(member.parent, staff.ReportsTo):
                holder = members_by_reference.get(str(member.parent.id), member)
            if isinstance(holder.run, staff.OpenRun):
                try:
                    work = ", ".join(_open_phase_ids(holder.run.path, watch)) or "Not recorded"
                except (OSError, ValueError, RecursionError) as error:
                    unavailable.append(UnavailableSource(f"staff work {reference}", str(error)))
        work_by_reference[reference] = f"{name}: {work}"
        return work_by_reference[reference]

    records, actions_count = _read_actions(watch, unavailable, skipped_action)
    rows = [action_row(record, names.get(record.requested_by, record.requested_by)) for record in records]

    with _requests_lock:
        try:
            answer = rebuild if rebuild is not None else rebuild_row.read(config, watch=watch)
        except (OSError, ValueError, TypeError, RecursionError) as error:
            answer = rebuild_row.RebuildAnswer((), True, needs=rebuild_row.RebuildNeedsUnavailable(str(error)))
        pending, requests_count, needs = _read_rebuild_requests(answer.needs, names, waiting_work, unavailable)
    compared_count = _compared_machines(answer)
    if watch is not None:
        _watch_completed_requests(watch)

    compared = compared_count.value
    working_directories: dict[str, str] = {}
    values: Mapping[str, str]
    try:
        values = rebuild_row.config_values(config)
    except (OSError, ValueError) as error:
        # Without its configuration the comparison has no source, so the count is unknown.
        values = {}
        unavailable.append(UnavailableSource("rebuild comparison", str(error)))
    for machine in rebuild_row.MACHINES:
        directory = values.get(f"rebuild.cwd.{machine}", "")
        if Path(directory).is_absolute() or directory.startswith("~/"):
            working_directories[machine] = directory

    machines = {request.machine for request in pending} | compared
    records_by_machine = {summary.newest["machine"]: summary.records for summary in needs}
    changes: dict[str, rebuild_row.ComparedChanges] = {}
    if (include_running_revision and machines) or (include_status_reasons and compared):
        try:
            changes = dict(rebuild_row.read_compared_changes(config, answer, watch=watch))
        except (OSError, ValueError, KeyError, TypeError) as error:
            unavailable.append(UnavailableSource("rebuild results", str(error), partial=True))
    visible_machines = tuple(machine for machine in rebuild_row.MACHINES if machine in machines)
    compared_machines = tuple(machine for machine in rebuild_row.MACHINES if machine in compared)
    visible_answer = replace(answer, compared=compared_machines, needs=needs)
    rebuild_reasons = status_rebuild_reasons(visible_answer, changes) if include_status_reasons else {}
    for machine in sorted(machines):
        active = tuple(sorted((request for request in pending if request.machine == machine),
                              key=lambda request: need.request_time(request.created_at)))
        requesters = {request.requester_reference for request in active if request.requester_reference}
        change = changes.get(machine)
        reason = (rebuild_row.changes_for_display(visible_answer, machine, change, records_by_machine.get(machine, ())).text()
                  if include_running_revision else "")
        comparison_current = (not answer.comparison_cache_stale and machine not in answer.unavailable_observed_needs
                              and bool(answer.current_expected_path(machine)))
        running_revision = change.active_revision if include_running_revision and comparison_current and change else ""
        rows.append(ForYouRow(
            f"rebuild/{machine}", "rebuild", f"Rebuild {machine}", "rebuild", machine, working_directories.get(machine, ""),
            ", ".join(dict.fromkeys(request.requested_by for request in active if request.requested_by)),
            reason, "; ".join(dict.fromkeys(request.waits for request in active)) or "Not recorded",
            active[0].created_at if active else "", "open", "automatic", "", active,
            requester_reference=next(iter(requesters)) if len(requesters) == 1 else "",
            running_revision=running_revision))
    return ForYouSnapshot(tuple(rows), tuple(unavailable), visible_machines, answer.refresh_due,
                          answer.comparison_deadline, rebuild_reasons,
                          _open_count(actions_count, requests_count, compared_count), members=members)


def read_for_status_line(config: Path | None = None, *,
                         rebuild: rebuild_row.RebuildAnswer | None = None, include_reasons: bool = False,
                         watch: need.SourceWatch | None = None) -> ForYouSnapshot:
    """Keep rebuild reasons when the action count is unavailable."""
    config = conf.path(rebuild_row.DEFAULT_CONFIG) if config is None else config
    try:
        return read(config, rebuild=rebuild, include_running_revision=False, include_status_reasons=include_reasons,
                    watch=watch)
    except RecursionError as error:
        answer = rebuild if rebuild is not None else rebuild_row.read(config, watch=watch)
        changes = rebuild_row.read_compared_changes(config, answer, watch=watch) if include_reasons and answer.compared else {}
        reasons = status_rebuild_reasons(answer, changes) if include_reasons else {}
        return ForYouSnapshot((), (UnavailableSource("For you", str(error)),), answer.machines, answer.refresh_due,
                              answer.comparison_deadline, reasons)


def global_action_count(rebuild: rebuild_row.RebuildAnswer | None = None) -> str:
    """Return a complete action count or an explicit unavailable result."""
    try:
        snapshot = read(rebuild=rebuild, include_running_revision=False)
        count = snapshot.count_with_current_stores()
    except (OSError, ValueError):
        return "unavailable"
    return str(count.value) if isinstance(count, KnownOpenCount) else "unavailable"


@dataclass(frozen=True)
class ConsoleAddress:
    host: str
    port: int


def console_address() -> ConsoleAddress:
    """Use the host override or the Tailscale address of the console host, with the server port."""
    host = os.environ.get("REVIEW_LINKS_HOST")
    if not host:
        peer = conf.read_or_repository("console").text("for_you.host")
        address = subprocess.check_output(
            tailscale.argv("ip", "-4", peer), text=True, stderr=subprocess.DEVNULL, timeout=2)
        host = str(IPv4Address(address.strip()))
    return ConsoleAddress(host, conf.read_or_repository("review_links").whole("server_port"))


def _console_count_payload() -> dict[str, object]:
    """Read the count view from the console host."""
    try:
        address = console_address()
        connection = HTTPConnection(address.host, address.port, timeout=2)
        try:
            connection.request("GET", "/console/for-you.json?view=count")
            response = connection.getresponse()
            if response.status != 200:
                return {}
            payload = cast(object, json.loads(response.read()))
        finally:
            connection.close()
    except (HTTPException, OSError, ValueError, subprocess.SubprocessError):
        return {}
    return cast(dict[str, object], payload) if isinstance(payload, dict) else {}


def console_action_count() -> str:
    """Read the global count from the console host."""
    fields = _console_count_payload()
    count = fields.get("count")
    return str(count) if fields.get("available") is True and type(count) is int and count >= 0 else "unavailable"


def console_status_line_actions() -> StatusLineActions:
    """Read the rebuild machines, reasons, and other count from the console host."""
    fields = _console_count_payload()
    machines = fields.get("rebuild_machines")
    supplied = cast(list[object], machines) if isinstance(machines, list) else []
    rebuilds = tuple(machine for machine in rebuild_row.MACHINES if machine in supplied)
    reasons: dict[str, str] = {}
    supplied_reasons = fields.get("rebuild_reasons")
    if isinstance(supplied_reasons, dict):
        recorded = cast(dict[str, object], supplied_reasons)
        for machine in rebuilds:
            reason = recorded.get(machine)
            if isinstance(reason, str) and reason.strip():
                reasons[machine] = rebuild_row.short_reason(reason)
    partial = fields.get("partial") is True
    if fields.get("available") is True or partial:
        if "other_count" not in fields and "rebuild_machines" not in fields:
            count = fields.get("count")
        else:
            count = fields.get("other_count")
        if type(count) is int and count >= 0:
            return StatusLineActions(rebuilds, count, partial=partial, rebuild_reasons=reasons)
    return StatusLineActions(rebuilds, rebuild_reasons=reasons)


def action_count(source: str, rebuild: rebuild_row.RebuildAnswer | None = None) -> str:
    """Read the action count from its selected source."""
    return console_action_count() if source == "--for-you-console" else global_action_count(rebuild)
