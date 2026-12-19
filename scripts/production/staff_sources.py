#!/usr/bin/env python3
"""Resolve staff membership and observe native worker identities."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from contextlib import redirect_stderr
import io
import json
import os
import shlex
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

from scripts.production import showrunners  # noqa: E402
from scripts.herdr import herdr_types  # noqa: E402
from scripts.production.production_doc import ProductionDocument  # noqa: E402
from scripts.production import staff, unit_config, session_staff  # noqa: E402
from scripts.production.development_roles import base_kind  # noqa: E402
from scripts.herdr import pane_launch  # noqa: E402
from scripts.herdr.place import HerdrPlace  # noqa: E402
from scripts.lib import agent_program, unit_runs  # noqa: E402
from scripts.message import list_keeper_identity, sessions  # noqa: E402
from scripts.agents import remote  # noqa: E402


# Matchers live in unit_lookup, so lower readers use the same join without an import cycle.
from scripts.production.unit_lookup import (  # noqa: E402
    ShowrunnerMember as ShowrunnerMember, UnitMember as UnitMember, ObservedUnit as ObservedUnit,
    MemberSelector as MemberSelector, MemberFound as MemberFound, NoSuchMember as NoSuchMember,
    UnitProduction as UnitProduction, MemberSources as _MemberSources,
    member_sources as _member_sources,
)
from scripts.production import unit_lookup  # noqa: E402

if TYPE_CHECKING:
    from scripts.herdr import pane_reader, herdr


def member(selector: MemberSelector, record: staff.StaffSnapshot) -> MemberFound | NoSuchMember:
    """Resolve pane identity or current production membership through the shared join."""
    return _MemberSources(()).member(selector, record)


def ensure_staff_showrunner(child: ProductionDocument, caller: str = "", *, runtime_id: str = "") -> staff.StaffRow:
    record = staff.initial_snapshot()
    found = member(ShowrunnerMember(child.name), record)
    location = staff.LiveDoc(remote.local_machine(), child.doc.resolve())
    if isinstance(found, MemberFound):
        if runtime_id and found.row.current_session != staff.native_id(runtime_id):
            raise staff.StaffRefused(f"{child.name}: native session conflicts with retained staff identity")
        if found.row.doc == location and isinstance(found.row.showrunner_log, staff.ShowrunnerLog):
            return pane_launch.staff_admitted(found.row)
        return pane_launch.staff_admitted(staff.ensure(found.row.kind, name=found.row.name, parent=found.row.parent,
            doc=location, showrunner_log=child.log_binding))
    kind: staff.Kind = "showrunner"
    if caller:
        parent = record.by_current_session(staff.runtime_id())
        matches = parent is not None and (
            (parent.kind == "test_producer" and parent.id == caller)
            or (base_kind(parent.kind) == "showrunner" and parent.name == caller))
        if not matches or parent is None:
            parent = showrunners.owner_for(caller, record)
        kind = staff.admission_kind(kind, child.name, parent_kind=parent.kind)
    # Attachment records the reporting link for a child showrunner.
    return pane_launch.staff_admitted(staff.ensure(kind, name=child.name, doc=location,
        showrunner_log=child.log_binding, runtime_id=runtime_id))


def showrunner_members(record: staff.StaffSnapshot) -> dict[str, staff.StaffRow]:
    """Return showrunner rows from the supplied staff snapshot."""
    return {row.name: row for row in record.find(kind="showrunner")}


def unit_parent(unit: str, session_id: str = "") -> UnitProduction:
    """Resolve the current staff edge through the stored member reference."""
    reference = session_staff.StoredReference(session_id) if session_id else session_staff.BY_NAME
    return unit_lookup.unit_parent(unit, reference, record=staff.snapshot())


LiveRole = str


@dataclass(frozen=True)
class WorkerOwner:
    key: str
    match: staff.StaffRow


BackendUnavailable = staff.BackendUnavailable


@dataclass(frozen=True)
class ClaudeSession:
    session_id: str


@dataclass(frozen=True)
class CodexThread:
    thread_id: str


@dataclass(frozen=True)
class WorkerObservation:
    row: staff.StaffRow
    owner: WorkerOwner
    identity: ClaudeSession | CodexThread | BackendUnavailable

    @property
    def name(self) -> str:
        return self.row.name





def _observation_session(value: ClaudeSession | CodexThread) -> str:
    return value.session_id if isinstance(value, ClaudeSession) else value.thread_id


def _problem(path: Path | str, error: object, *, pid: int = 0) -> None:
    message = f"staff sources: {path}: {error}".replace("\n", " ").replace("\r", " ")
    if not session_staff.collect_anomaly(f"pid {pid} (codex): {message}" if pid else message, pid=pid):
        print(message, file=sys.stderr)


def pane_holds_staff_member(record: staff.StaffSnapshot, sources: _MemberSources, pane: str) -> bool:
    """Join a pane's retained launch to the supplied staff snapshot."""
    for launch in sources.launches:
        if launch.get("pane_id") != pane or launch.get("ended"):
            continue
        if record.by_member_reference(pane_launch.reference_id(launch)) is not None:
            return True
    return False


@dataclass(frozen=True)
class UnprovedCodexPaneThread:
    """The process has no proved Herdr placement."""

    reason: str


@dataclass(frozen=True)
class UnreportedCodexPane:
    """Herdr reports a fresh Codex launch or a pane that has disappeared."""

    place: HerdrPlace
    reason: str
    missing: bool

    def may_belong_to(self, worker: staff.StaffRow, sources: _MemberSources, pid: int,
                      environment: Mapping[str, str]) -> bool:
        from scripts.herdr import pane_reader

        references = (worker.id, worker.current_session)
        panes = (self.place.pane, environment.get("HERDR_PANE_ID", self.place.pane))
        if environment.get("CODEX_THREAD_ID") in references or any(
            launch.get("pane_id") in panes and not launch.get("ended")
            and (pane_launch.reference_id(launch) in references or launch.get("session_id") in references)
            for launch in sources.launches
        ):
            return True
        if not self.missing:
            return False
        # The pane can close between the process scan and the Herdr read.
        try:
            identity = pane_reader.codex_launch_identity(pid, "")
        except (FileNotFoundError, ProcessLookupError):
            from scripts.message import process_table

            return pid in process_table.snapshot()
        if isinstance(identity, pane_reader.CodexLaunchIdentityUnknown):
            return True
        return not isinstance(identity, pane_reader.StartingCodexPane) and identity.id in references


@dataclass(frozen=True)
class NoStandaloneCodexThread:
    """The process outside Herdr reports no conversation."""


type PaneForeground = (pane_reader.ForegroundPaneAgent | pane_reader.ObservedEmpty
                       | pane_reader.UnknownPaneOwner | UnreportedCodexPane)


class CodexProcessThreads:
    """Read each pane's Codex proof once during a report."""

    def __init__(self) -> None:
        self.panes: dict[HerdrPlace, PaneForeground] = {}
        self.conversations: dict[HerdrPlace, herdr.ProvedMatch[str] | UnreportedCodexPane | pane_reader.UnknownPaneOwner] = {}

    @cached_property
    def list_keeper(self) -> list_keeper_identity.KeeperHolder | list_keeper_identity.NoKeeperHolder:
        """One staff read serves every process of a report."""
        return list_keeper_identity.holder()

    def _foreground(self, place: HerdrPlace) -> PaneForeground:
        from scripts.herdr import pane_reader, herdr

        try:
            result = herdr.Herdr(place.session).result("pane", "process-info", "--pane", place.pane)
            return pane_reader.pane_foreground(place, pane_reader.json_object(result.get("process_info"), "Codex pane process info"))
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            if isinstance(error, herdr_types.HerdrFailure) and error.code == "pane_not_found":
                return UnreportedCodexPane(place, str(error), missing=True)
            return pane_reader.UnknownPaneOwner(place, str(error))

    def _pane_thread(self, place: HerdrPlace, owner: pane_reader.ProvedCodexForeground
                     ) -> herdr.ProvedMatch[str] | UnreportedCodexPane | pane_reader.UnknownPaneOwner:
        from scripts.herdr import pane_reader, herdr

        try:
            result = herdr.Herdr(place.session).result("pane", "get", place.pane)
            pane = pane_reader.json_object(result.get("pane"), "Codex pane")
            native = pane_reader.read_foreground_pane_owner(owner, {**pane, "pane_id": place.pane})
            return herdr.ProvedMatch(native.current_identity)
        except pane_reader.CodexPaneStarting as error:
            return UnreportedCodexPane(place, unit_lookup.codex_launch_reason(error), missing=False)
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            if isinstance(error, herdr_types.HerdrFailure) and error.code == "pane_not_found":
                return UnreportedCodexPane(place, str(error), missing=True)
            return pane_reader.UnknownPaneOwner(place, str(error))

    def thread(self, pid: int, environment: Mapping[str, str]
               ) -> herdr.CheckedPane[str] | UnreportedCodexPane | UnprovedCodexPaneThread | NoStandaloneCodexThread:
        from scripts.herdr import pane_reader, herdr

        place = pane_reader.process_placement(pid, environment=environment)
        if isinstance(place, pane_reader.UnprovedHerdrPlacement):
            return UnprovedCodexPaneThread(place.reason)
        if isinstance(place, pane_reader.NotInHerdr):
            try:
                identity = pane_reader.codex_resume_thread(pid)
            except (OSError, ValueError):
                identity = environment.get("CODEX_THREAD_ID", "")
            return herdr.ProvedMatch(identity) if identity else NoStandaloneCodexThread()
        if place not in self.panes:
            self.panes[place] = self._foreground(place)
        owner = self.panes[place]
        if isinstance(owner, (pane_reader.ObservedEmpty, pane_reader.UnknownPaneOwner, UnreportedCodexPane)):
            return owner
        if owner.pid != pid:
            return herdr.ProvedOtherOwner(owner)
        if not isinstance(owner, pane_reader.ProvedCodexForeground):
            return pane_reader.UnknownPaneOwner(place, "the foreground process did not prove a Codex owner")
        if place not in self.conversations:
            self.conversations[place] = self._pane_thread(place, owner)
        return self.conversations[place]

    def check(self, pid: int, identity: str) -> session_staff.ReportProcessIdentity:
        from scripts.herdr import pane_reader, herdr

        native = identity
        if pid and not native:
            try:
                result = self.thread(pid, pane_reader.process_environment(pid))
                if isinstance(result, herdr.ProvedMatch):
                    native = result.owner
            except (OSError, ValueError, herdr_types.HerdrFailure):
                pass
        return session_staff.ReportProcessIdentity(
            native, bool(native) and self.list_keeper == list_keeper_identity.KeeperHolder(staff.StaffId(native)))


@dataclass(frozen=True)
class UnpublishedWorker:
    """A backend publication still requires a staff row."""

    inbox: Path
    identity: staff.StaffId
    parent: staff.StaffId


@dataclass(frozen=True)
class PendingPublicationEvidence:
    """Read-only backend publications and every damaged inbox, in pathname order."""

    workers: tuple[UnpublishedWorker, ...]
    diagnostics: tuple[str, ...]


def pending_publication_evidence(run: Path) -> PendingPublicationEvidence:
    """Read all inboxes without invoking the writer's empty-file recovery."""
    from scripts.agents import worker_lifecycle

    pending: list[UnpublishedWorker] = []
    diagnostics: list[str] = []
    for path in sorted(run.glob("*.pending.json")):
        try:
            text = path.read_text(encoding="utf-8")
            value: object = cast(object, json.loads(text)) if text else dict[str, object]()
            fields = worker_lifecycle.validate_worker_state(path, value)
            raw = fields.get("unpublished_thread")
            if raw is None:
                continue
            if not isinstance(raw, dict):
                raise staff.StaffUnreadable(f"{path}: invalid unfinished backend evidence")
            backend = cast(dict[str, object], raw)
            native, parent = backend.get("id"), backend.get("parent")
            if not isinstance(native, str) or not isinstance(parent, str):
                raise staff.StaffUnreadable(f"{path}: unfinished backend needs native identity and parent")
            pending.append(UnpublishedWorker(path, staff.native_id(native), staff.native_id(parent)))
        except (OSError, UnicodeError, ValueError) as error:
            diagnostics.append(str(error))
    return PendingPublicationEvidence(tuple(pending), tuple(diagnostics))


class _WorkerSources:
    """Read worker membership from staff and session activity from live processes."""

    def __init__(self, record: staff.StaffSnapshot, sources: _MemberSources,
                 *,
                 dependencies: staff.RecordInputs | None = None, stopping: staff.StaffRow | None = None) -> None:
        self.record: staff.StaffSnapshot = record
        self.dependencies: staff.RecordInputs = dependencies if dependencies is not None else staff.RecordInputs(set(record.inputs))
        self.inputs: set[str] = self.dependencies.paths
        self.identities: dict[staff.StaffId, dict[str, str]] = {}
        registry = sessions.read_registry(dependencies=self.dependencies)
        self.claude_registry_incomplete: bool = bool(registry.unreadable)
        self.codex_scan_incomplete: bool = False
        for path in registry.unreadable:
            if path.exists():
                _problem(path, "session registry is unreadable")
        self.running: dict[str, sessions.SessionRecord] = {
            item.record["sessionId"]: item.record for item in registry.entries if sessions.running_session(item.record)
        }
        self.native_running: dict[str, dict[str, str]] = {
            identity: {"claude": identity} for identity in self.running}
        from scripts.message import process_table
        from scripts.herdr import pane_reader, herdr
        try:
            processes = process_table.snapshot()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.codex_scan_incomplete = True
            _problem("Codex processes", error)
            processes = {}
        threads = CodexProcessThreads()
        for process in processes.values():
            try:
                try:
                    arguments = shlex.split(process.arguments)
                except ValueError as error:
                    if not herdr.is_codex_process(process.arguments.split()):
                        continue
                    self.codex_scan_incomplete = True
                    _problem(f"Codex process scan: pid {process.pid}", error, pid=process.pid)
                    continue
                if not herdr.is_codex_process(arguments) or agent_program.codex_thread_host(arguments):
                    continue
                try:
                    environment = pane_reader.process_environment(process.pid)
                except (OSError, herdr_types.HerdrFailure):
                    if process.pid in process_table.snapshot():
                        raise
                    continue
                match threads.thread(process.pid, environment):
                    case herdr.ProvedOtherOwner() | pane_reader.ObservedEmpty():
                        continue
                    case UnreportedCodexPane() as pane_state:
                        _problem(f"Codex process {process.pid}", pane_state.reason, pid=process.pid)
                        if stopping is None or pane_state.may_belong_to(stopping, sources, process.pid, environment):
                            self.codex_scan_incomplete = True
                    case pane_reader.UnknownPaneOwner(reason=reason) | UnprovedCodexPaneThread(reason=reason):
                        self.codex_scan_incomplete = True
                        _problem(f"Codex process {process.pid}", reason, pid=process.pid)
                    case herdr.ProvedMatch(owner=native):
                        if (not session_staff.report_process(process.pid, native).is_list_keeper
                                and record.by_current_session(native) is not None):
                            self.native_running[native] = {"codex": native}
                    case NoStandaloneCodexThread():
                        if (pane := environment.get("HERDR_PANE_ID", "")) and pane_holds_staff_member(record, sources, pane):
                            self.codex_scan_incomplete = True
                            _problem(f"Codex process {process.pid} in pane {pane}",
                                     "cannot read its thread; staff status may be incomplete", pid=process.pid)
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                self.codex_scan_incomplete = True
                _problem(f"Codex process {process.pid}", error, pid=process.pid)
        for row in record.rows:
            identity = self.native_running.get(row.current_session)
            if identity is not None:
                self.identities[row.id] = identity

    def collect(self, *, current_only: bool = False) -> tuple[WorkerObservation, ...]:
        observations: list[WorkerObservation] = []
        for row in self.record.find(kind="worker"):
            parent = self.record.parent_of(row)
            if parent is None:
                _problem(row.id, "worker parent is unavailable")
                continue
            if current_only and row.current_session not in self.native_running:
                continue
            backend = self.record.backends.get(row.id)
            identity = (ClaudeSession(row.current_session) if isinstance(backend, staff.ClaudeBackend) else
                        CodexThread(row.current_session) if isinstance(backend, staff.CodexBackend) else BackendUnavailable())
            observations.append(WorkerObservation(row, WorkerOwner(f"staff:{parent.id}", parent), identity))
        return tuple(observations)


@dataclass(frozen=True)
class WorkerScanComplete:
    pass


@dataclass(frozen=True)
class WorkerScanIncomplete:
    claude: bool
    codex: bool


@dataclass(frozen=True)
class WorkerEvidence:
    """Raw ownership observations, including workers not yet represented in staff."""

    workers: tuple[WorkerObservation, ...]
    identities: dict[staff.StaffId, dict[str, str]]
    diagnostics: tuple[str, ...]
    completeness: WorkerScanComplete | WorkerScanIncomplete


def observe_workers(record: staff.StaffSnapshot, sources: _MemberSources, *,
                    current_only: bool = False, stopping: staff.StaffRow | None = None) -> WorkerEvidence:
    """Expose the shared scanner without dropping missing rows or acquiring a lock."""
    errors = io.StringIO()
    with redirect_stderr(errors):
        scan = _WorkerSources(record, sources, stopping=stopping)
        observed = scan.collect(current_only=current_only)
    if scan.claude_registry_incomplete:
        _ = errors.write("Claude session registry is incomplete\n")
    diagnostics = tuple(errors.getvalue().splitlines())
    completeness = (WorkerScanIncomplete(scan.claude_registry_incomplete, scan.codex_scan_incomplete)
                    if scan.claude_registry_incomplete or scan.codex_scan_incomplete else WorkerScanComplete())
    return WorkerEvidence(observed, scan.identities, diagnostics, completeness)


def production_units(slug: str) -> tuple[staff.StaffRow, ...]:
    """Read unit membership for the staff pause and resume commands."""
    record = staff.snapshot()
    return session_staff.production_members(record).get(slug, ())


def _live_member(row: staff.StaffRow, role: LiveRole, identity: Mapping[str, str]) -> dict[str, object]:
    """Keep the schema-3 member fields independent of stored location fields."""
    return {"id": row.id, "kind": row.kind, "name": row.name, "parent": row.parent.id if isinstance(row.parent, staff.ReportsTo) else None,
            "current_session": row.current_session, "role": role, "identity": dict(identity)}


def live() -> dict[str, object]:
    """Read one owner snapshot and project identities without changing any source."""
    try:
        record = staff.snapshot()
        dependencies = staff.RecordInputs(set(record.inputs))
        sources = _member_sources(dependencies=dependencies)
    except staff.StaffUnreadable as error:
        _problem("staff membership", error)
        return {"schema": 3, "complete": False, "problems": [str(error)]}
    pane_workers: dict[staff.StaffId, dict[str, object]] = {}
    pane_problems: list[str] = []
    try:
        parents = session_staff.pane_parents(record)
        if parents:
            from scripts.herdr import worker_panes

            for states in worker_panes.observe_parents(parents, record).values():
                for state in states:
                    row = state.row
                    backend = record.backends.get(row.id)
                    identity = ({"claude": row.current_session} if isinstance(backend, staff.ClaudeBackend) else
                                {"codex": row.current_session} if isinstance(backend, staff.CodexBackend) else {})
                    value = _live_member(row, row.name, identity)
                    value["pane_state"] = ("open" if isinstance(state, worker_panes.OpenWorker) else
                                           "stopped" if isinstance(state, worker_panes.StoppedWorker) else
                                           "closed" if isinstance(state, worker_panes.ClosedWorker) else
                                           "unknown" if isinstance(state, worker_panes.ProcessUnknownWorker) else "incomplete")
                    if isinstance(state, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
                        reason = f"{row.name}: {state.reason}"
                        pane_problems.append(reason)
                        _problem(row.name, state.reason)
                    pane_workers[row.id] = value
    except (OSError, ValueError) as error:
        pane_problems.append(str(error))
        _problem("pane workers", error)
    scan = _WorkerSources(record, sources, dependencies=dependencies)
    observed = scan.collect()
    members: dict[staff.StaffId, dict[str, object]] = {}
    unregistered = sorted(identity for identity in scan.native_running if record.by_current_session(identity) is None)
    for identity in unregistered:
        _problem(identity, "current native session has no staff row; identity publication is incomplete")
    incomplete = bool(unregistered or pane_problems) or scan.claude_registry_incomplete or scan.codex_scan_incomplete
    for root in unit_runs.run_roots(os.environ.get("ROSTER_RUN_ROOT")):
        for run in sorted({path.parent for path in root.glob("*/*.pending.json")}):
            publications = pending_publication_evidence(run)
            for diagnostic in publications.diagnostics:
                incomplete = True
                _problem(run, diagnostic)
            for pending in publications.workers:
                if record.by_current_session(pending.identity) is None:
                    unregistered.append(pending.identity)
                    incomplete = True
                    _problem(pending.identity, "backend publication is unfinished")
    active_ids = {row.id for kind in ("unit", "showrunner", "producer") for row in staff.active(record, kind)}
    resolver = session_staff.RowResolver(record, dependencies=dependencies)
    for row in record.rows:
        identity = scan.identities.get(row.id) if row.id in active_ids else None
        if row.kind != "worker" and identity is not None and row.current_session in identity.values():
            problems: list[str] = []
            document = resolver.production_doc(row)
            if row.kind != "producer" and not isinstance(document, session_staff.ProductionDoc):
                problems.append(f"production doc could not be read: {document.reason}")
            if row.kind == "unit":
                branch = resolver.unit_branch(row)
                if not isinstance(branch, session_staff.Branch):
                    problems.append(branch.reason)
                try:
                    config = resolver.unit_config(row)
                except unit_config.ConfigRefused as error:
                    problems.append(str(error))
                else:
                    if not isinstance(config, unit_config.UnitConfig):
                        problems.append(config.reason if not isinstance(config, session_staff.NoUnitConfig)
                                        else "no unit configuration")
            if problems:
                incomplete = True
                _problem(row.name, "; ".join(dict.fromkeys(problems)))
            if row.kind == "showrunner" and isinstance(document, session_staff.DocumentUnavailable):
                continue
            member = _live_member(row, row.kind, identity)
            parent = record.by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None
            if row.kind == "showrunner" and parent is not None and isinstance(parent.doc, staff.WrappedDoc):
                member["parent"] = None
            members[row.id] = member
    for entry in observed:
        row = entry.row
        if entry.owner.match.id not in active_ids:
            continue
        if row.id in pane_workers:
            members[row.id] = pane_workers[row.id]
            continue
        worker_identity = ({"claude": entry.identity.session_id} if isinstance(entry.identity, ClaudeSession)
                           else {"codex": entry.identity.thread_id} if isinstance(entry.identity, CodexThread) else {})
        if isinstance(entry.identity, BackendUnavailable):
            incomplete = True
            _problem(row.name, "worker backend is unavailable")
        member = _live_member(row, row.name, worker_identity)
        members[row.id] = member
    # Every emitted edge ends inside this document, even if source evidence is incomplete.
    while missing := [key for key, member in members.items()
                      if member["parent"] is not None and member["parent"] not in members]:
        for key in missing:
            incomplete = True
            member = members[key]
            parent_id = cast(staff.StaffId, member["parent"])
            parent = record.by_id(parent_id)
            if parent is None:
                _problem(key, "parent staff row is unavailable")
                del members[key]
                continue
            _problem(parent.id, "parent has no current session evidence")
            members[parent.id] = _live_member(parent, "unit" if parent.kind == "unit" else "showrunner", {})
    return {"schema": 3, "inputs": sorted(scan.inputs), "members": [members[key] for key in sorted(members)],
            "complete": not incomplete, "unregistered": sorted(set(unregistered)),
            **({"problems": pane_problems} if pane_problems else {})}


def cli_live() -> int:
    """Keep source failures on the same staff CLI exception boundary when run as a script."""
    def run() -> int:
        print(json.dumps(live(), sort_keys=True))
        return 0

    return staff.cli_result(run)



def require_worker_stopped(record: staff.StaffSnapshot, identity: staff.StaffId) -> None:
    """Refuse removal while worker or peer evidence still names the native id."""
    member = record.by_id(identity)
    evidence = observe_workers(record, session_staff.member_sources(), current_only=True, stopping=member)
    for diagnostic in evidence.diagnostics:
        print(f"anomaly: {diagnostic}", file=sys.stderr)
    current_session = member.current_session if member is not None else identity
    if identity in evidence.identities or any(
        not isinstance(worker.identity, BackendUnavailable)
        and current_session == _observation_session(worker.identity) for worker in evidence.workers
    ):
        raise staff.StaffRefused(f"{identity}: native worker is current; stop it before removing its row")
    incomplete = evidence.completeness
    backend = record.backends.get(identity)
    if isinstance(incomplete, WorkerScanIncomplete) and (
        (incomplete.claude and not isinstance(backend, staff.CodexBackend))
        or (incomplete.codex and not isinstance(backend, staff.ClaudeBackend))
    ):
        raise staff.StaffRefused(f"{identity}: native worker state is uncertain; cannot remove its row")
    # Remote process evidence belongs to the roster's one peer reader.
    row = record.by_id(identity)
    while row is not None:
        location = row.worktree if isinstance(row.worktree, (staff.PresentWorktree, staff.RemovedWorktree)) else row.doc
        if isinstance(location, (staff.PresentWorktree, staff.RemovedWorktree, staff.LiveDoc, staff.WrappedDoc)):
            if location.machine != remote.local_machine():
                from scripts.message import roster
                peer = roster.peer_snapshot(os.environ)
                if isinstance(peer, roster.PeerNotReached):
                    raise staff.StaffRefused(f"{identity}: remote native session state is uncertain: {peer.reason}")
                for diagnostic in peer.problems:
                    print(f"anomaly: {diagnostic}", file=sys.stderr)
                for entry in peer.entries:
                    native = (entry.session.session_id if isinstance(entry.session, roster.ClaudeSession)
                              else entry.thread.thread_id if isinstance(entry.thread, roster.CodexThread) else "")
                    if native == current_session:
                        raise staff.StaffRefused(f"{identity}: native session is live on {entry.machine}; stop it before removing its row")
                if peer.problems:
                    raise staff.StaffRefused(f"{identity}: remote native session state is uncertain")
            break
        row = record.by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None


