"""Read pane launch options and resolve current staff and native facts."""
from __future__ import annotations

import fcntl
import json
import os
import sys
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TypedDict, cast, overload
from enum import Enum
from importlib import import_module
from uuid import uuid4

if TYPE_CHECKING:
    from scripts.production.session_labels import StaffLabels

from scripts.production.development_roles import base_kind
from scripts.message import sessions
from scripts.herdr.place import HerdrPlace
from scripts.herdr import herdr_types, pane_reader
from scripts.herdr.launch_records import (
    LaunchPublication as LaunchPublication,
    NativePaneLaunch as NativePaneLaunch,
    PaneLaunch as PaneLaunch,
    LaunchOptions as LaunchOptions,
    StaffPaneLaunch as StaffPaneLaunch,
    newest_publication as newest_publication,
    pane_publication_lock,
    record_directory as record_directory,
    read_entries as read_entries,
    read_strict as read_strict,
    saved_kind as saved_kind,
    validate_pane_launch,
)
from scripts.lib.berth_bound import BOUND_PHASE_ENVIRONMENT
from scripts.lib.probe_session import PROBE_ENV
from scripts.lib import atomic_file, legacy_identity, models_registry
from scripts.lib.claude_flags import LaunchArguments, parse_claude_arguments
from scripts.herdr.pane_env import BERTH_SESSION_ENV as BERTH_SESSION_ENV, CODE_MODE_ENV as CODE_MODE_ENV
from scripts.production import development_roles, staff

# The launch environment a resume must give back. Credentials never enter the record.
BERTH_BOUND_ENV = BOUND_PHASE_ENVIRONMENT
KEPT_NAMES = frozenset({"ENABLE_TOOL_SEARCH", BERTH_SESSION_ENV, PROBE_ENV, CODE_MODE_ENV})
# Claude flags whose value the resume repeats; every other argument stays out of the record.
NAME_FLAGS = frozenset({"-n", "--name"})
MODEL_FLAGS = frozenset({"--model"})
PRODUCER_LAUNCH_REQUEST_ENV = "HERDR_PRODUCER_LAUNCH_REQUEST"
CLAUDE_FORK_NAME_ENV = "CLAUDE_DEFER_FORK_PUBLICATION"


class CurrentLaunch(NativePaneLaunch):
    """Current launch facts combine staff ownership with retained launch options."""

    staff_id: NotRequired[str]


@dataclass(frozen=True)
class ImplicitClaudeHome:
    """Claude uses this HOME with no CLAUDE_CONFIG_DIR."""

    home: Path

    @property
    def config_dir(self) -> Path:
        return self.home / ".claude"

    @property
    def settings_file(self) -> Path:
        return self.home / ".claude.json"

    def environment(self, base: Mapping[str, str]) -> dict[str, str]:
        environment = {**base, "HOME": str(self.home), "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1"}
        _ = environment.pop("CLAUDE_CONFIG_DIR", None)
        return environment


class SelectedClaudeAccount(Enum):
    USE_SELECTION = "use the selected account"


def implicit_claude_home(entry: PaneLaunch) -> ImplicitClaudeHome | SelectedClaudeAccount:
    if home := entry.get("implicit_claude_home"):
        return ImplicitClaudeHome(Path(home))
    return SelectedClaudeAccount.USE_SELECTION


def retain_implicit_claude_home(entry: CurrentLaunch, environment: Mapping[str, str]) -> None:
    """Keep the home of a standalone Claude session without storing credentials."""
    home = Path(environment.get("HOME", ""))
    if saved_kind(entry) == "claude" and "CLAUDE_CONFIG_DIR" not in environment and home.is_absolute():
        entry["implicit_claude_home"] = str(home)
        entry["config_dir"] = str(ImplicitClaudeHome(home).config_dir)


class NativeProfileReader(Protocol):
    def process_arguments(self, pid: int) -> list[str]: ...
    def verify_native_profile(self, settings: models_registry.LaunchSettings, arguments: Sequence[str],
                              environment: Mapping[str, str], home: Path) -> None: ...


@dataclass(frozen=True)
class ProducerForkReceipt:
    source_member: staff.StaffId
    source_session: staff.StaffId
    clone_member: staff.StaffId
    clone_session: staff.StaffId
    pid: int
    started: str
    pane: str


class ProducerOwnerFromStaff(Enum):
    CURRENT = "the start uses the current staff binding"


class ProducerProfileCheck(Enum):
    LAUNCH_ARGUMENTS = "launch_arguments"
    LIVE_TRANSFER = "live_transfer"
    LIVE_ADOPTION = "live_adoption"


@dataclass(frozen=True)
class ProducerLaunchRequest:
    """The parent operation's selected conversation, backend, folder, and account."""

    member: staff.StaffId
    session: staff.StaffId
    kind: Literal["claude", "codex"]
    folder: Path
    home: Path
    settings: models_registry.LaunchSettings | ProducerOwnerFromStaff = ProducerOwnerFromStaff.CURRENT
    revision: str = ""
    fork: ProducerForkReceipt | ProducerOwnerFromStaff = ProducerOwnerFromStaff.CURRENT
    owner_generation: int | ProducerOwnerFromStaff = ProducerOwnerFromStaff.CURRENT
    profile_check: ProducerProfileCheck = ProducerProfileCheck.LAUNCH_ARGUMENTS

    @property
    def environment_key(self) -> str:
        return producer_launch_request_key(self.member)

    def environment(self, base: Mapping[str, str]) -> dict[str, str]:
        """Give the child process the selected launch request."""
        fields: dict[str, object] = {
            "member": self.member, "session": self.session, "kind": self.kind,
            "folder": str(self.folder), "home": str(self.home)}
        if self.revision:
            fields["revision"] = self.revision
        if isinstance(self.settings, models_registry.LaunchSettings):
            fields["settings"] = self.settings
        if isinstance(self.fork, ProducerForkReceipt):
            fields["fork"] = vars(self.fork)
        if isinstance(self.owner_generation, int):
            fields["owner_generation"] = self.owner_generation
        if self.profile_check is not ProducerProfileCheck.LAUNCH_ARGUMENTS:
            fields["profile_check"] = self.profile_check.value
        return {**base, self.environment_key: json.dumps(fields)}

    def expected_launch(self, entry: NativePaneLaunch) -> CurrentLaunch:
        expected = cast(CurrentLaunch, entry.copy())
        expected.update(staff_id=self.member, session_id=self.session, kind=self.kind, cwd=str(self.folder), config_dir=str(self.home))
        return expected


class ProducerLaunchFromStaff(Enum):
    CURRENT = "publication outside a parent launch operation"


def process_producer_launch_request(member: staff.StaffId) -> ProducerLaunchRequest | ProducerLaunchFromStaff:
    """Read the launch request from the publisher's process environment."""
    encoded = os.environ.get(producer_launch_request_key(member))
    if encoded is None:
        return ProducerLaunchFromStaff.CURRENT
    request = cast(ProducerLaunchRequestFields, json.loads(encoded))
    settings = request.get("settings")
    fork = request.get("fork")
    return ProducerLaunchRequest(request["member"], request["session"], request["kind"],
        Path(request["folder"]), Path(request["home"]),
        settings=models_registry.LaunchSettings(*settings) if settings is not None else ProducerOwnerFromStaff.CURRENT,
        revision=request.get("revision", ""), fork=ProducerForkReceipt(**fork) if fork is not None else ProducerOwnerFromStaff.CURRENT,
        owner_generation=request.get("owner_generation", ProducerOwnerFromStaff.CURRENT),
        profile_check=ProducerProfileCheck(request.get("profile_check", ProducerProfileCheck.LAUNCH_ARGUMENTS.value)))


def producer_launch_request_key(member: staff.StaffId) -> str:
    return PRODUCER_LAUNCH_REQUEST_ENV + member.encode().hex()


class ProducerForkFields(TypedDict):
    source_member: staff.StaffId
    source_session: staff.StaffId
    clone_member: staff.StaffId
    clone_session: staff.StaffId
    pid: int
    started: str
    pane: str


class ProducerLaunchRequestFields(TypedDict):
    member: staff.StaffId
    session: staff.StaffId
    kind: Literal["claude", "codex"]
    folder: str
    home: str
    settings: NotRequired[tuple[Literal["claude", "codex"], str, str, str]]
    revision: NotRequired[str]
    fork: NotRequired[ProducerForkFields]
    owner_generation: NotRequired[int]
    profile_check: NotRequired[str]


@contextmanager
def producer_launch_request(request: ProducerLaunchRequest) -> Generator[None]:
    """Give direct publishers the same request as the child process."""
    previous = os.environ.get(request.environment_key)
    os.environ.update(request.environment({}))
    try:
        yield
    finally:
        if previous is None:
            del os.environ[request.environment_key]
        else:
            os.environ[request.environment_key] = previous


@dataclass(frozen=True)
class ProducerProfileStop:
    """The producer and program that the profile change stops."""

    member: staff.StaffId
    session: staff.StaffId
    kind: staff.NativeFamily


_producer_publication_configuration = ContextVar[
    models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration | ProducerProfileStop
](
    "producer_publication_model", default=models_registry.FRESH_LAUNCH_CONFIGURATION
)


@contextmanager
def producer_publication_configuration(
    configuration: models_registry.LaunchModelConfiguration | ProducerProfileStop,
) -> Generator[None]:
    """Use the launch configuration or the source program for this publication."""
    scope = _producer_publication_configuration.set(configuration)
    try:
        yield
    finally:
        _producer_publication_configuration.reset(scope)


@dataclass(frozen=True)
class StaffLaunchReference:
    """The fixed staff owner supplies the current launch facts."""

    id: staff.StaffId


@dataclass(frozen=True)
class NativeLaunchReference:
    """An unstaffed native session retains its saved launch facts."""

    session: str


def reference_id(entry: Mapping[str, object]) -> str:
    """Read the retained staff or native reference without projecting staff facts."""
    return str(entry.get("staff_id", entry.get("session_id", "")))


def launch_reference(entry: Mapping[str, object], record: staff.StaffSnapshot) -> StaffLaunchReference | NativeLaunchReference:
    if isinstance(identity := entry.get("staff_id"), str):
        return StaffLaunchReference(staff.StaffId(identity))
    reference = entry.get("session_id", "")
    owner = record.by_member_reference(reference) if isinstance(reference, str) else None
    return StaffLaunchReference(owner.id) if owner is not None else NativeLaunchReference(str(entry.get("session_id", "")))


def _native_reference_names(record: staff.StaffSnapshot, entries: Mapping[str, PaneLaunch]
                            ) -> Iterator[tuple[str, NativeLaunchReference]]:
    for entry in entries.values():
        native = launch_reference(entry, record)
        if isinstance(native, NativeLaunchReference):
            yield native.session, native
            if isinstance(name := entry.get("name"), str):
                yield name, native


def named_references(name: str, record: staff.StaffSnapshot,
                     entries: Mapping[str, PaneLaunch]) -> set[StaffLaunchReference | NativeLaunchReference]:
    """Resolve a staff name or a retained native name without reading display labels."""
    references: set[StaffLaunchReference | NativeLaunchReference] = {
        StaffLaunchReference(row.id) for row in record.rows
        if name in (row.name, row.id, row.current_session)}
    references.update(reference for alias, reference in _native_reference_names(record, entries) if alias == name)
    return references


def index_reference_names(record: staff.StaffSnapshot, entries: Mapping[str, PaneLaunch]
                          ) -> dict[str, set[StaffLaunchReference | NativeLaunchReference]]:
    """Index the names and IDs used to resolve panes."""
    references: dict[str, set[StaffLaunchReference | NativeLaunchReference]] = {}
    for row in record.rows:
        staffed = StaffLaunchReference(row.id)
        for name in (row.name, row.id, row.current_session):
            references.setdefault(name, set()).add(staffed)
    for name, native in _native_reference_names(record, entries):
        references.setdefault(name, set()).add(native)
    return references


@dataclass(frozen=True)
class LaunchPublications:
    entries: Mapping[Path, dict[str, PaneLaunch]]
    by_reference: Mapping[str, tuple[int, LaunchPublication]]

    @classmethod
    def read(cls, directory: Path) -> LaunchPublications:
        """Read and validate the launch files within one publication lock."""
        if not directory.exists():
            return cls({}, {})
        with pane_publication_lock(directory):
            entries = {path: read_strict(path) for path in sorted(directory.glob("*.json"))}
        by_reference: dict[str, tuple[int, LaunchPublication]] = {}
        publications = (LaunchPublication(path, entry) for path, panes in entries.items() for entry in panes.values())
        for position, publication in enumerate(publications):
            identity = reference_id(publication.entry)
            previous = by_reference.get(identity)
            if previous is None or publication.entry["written_at"] > previous[1].entry["written_at"]:
                by_reference[identity] = (position, publication)
        return cls(entries, by_reference)

    def newest(self, references: Sequence[str]) -> LaunchPublication | None:
        """Use file and entry order to break ties between matching launches."""
        matches = (match for identity in references if (match := self.by_reference.get(identity)) is not None)
        newest = max(matches, key=lambda match: (match[1].entry["written_at"], -match[0]), default=None)
        return newest[1] if newest is not None else None


class UnknownNativePane(Protocol):
    @property
    def pane(self) -> str: ...


class NativePaneScan(Protocol):
    @property
    def found(self) -> Mapping[staff.StaffId, Sequence[Mapping[str, object]]]: ...
    @property
    def unknown(self) -> Sequence[UnknownNativePane]: ...


class NativePaneServer(Protocol):
    session: str
    def panes(self) -> Sequence[Mapping[str, object]]: ...
    def scan_row_panes(self, record: staff.StaffSnapshot, panes: list[dict[str, object]]) -> NativePaneScan: ...
    def pane_activity(self, pane: str) -> object: ...
    def result(self, *arguments: str) -> dict[str, object]: ...


@dataclass(frozen=True)
class NativePaneEvidence:
    """The current server panes and their decoded native owners."""

    panes: Sequence[Mapping[str, object]]
    scan: NativePaneScan


class ReadNativePanes(Enum):
    CURRENT = "read the current native processes"


class PaneProcessUnreadable(ValueError):
    """The retained pane's current process could not be read."""


def reference_panes(reference: StaffLaunchReference | NativeLaunchReference,
                    record: staff.StaffSnapshot, client: NativePaneServer,
                    entries: Mapping[str, PaneLaunch], *,
                    evidence: NativePaneEvidence | ReadNativePanes = ReadNativePanes.CURRENT,
                    strict_retained_reads: bool = False) -> list[dict[str, object]]:
    """Select the current native pane, or its newest retained shell after the process stops."""
    owner = record.by_id(reference.id) if isinstance(reference, StaffLaunchReference) else None
    if isinstance(reference, StaffLaunchReference) and owner is None:
        return []
    panes: Sequence[Mapping[str, object]]
    found: Mapping[staff.StaffId, Sequence[Mapping[str, object]]]
    if isinstance(evidence, ReadNativePanes):
        panes = [dict(pane) for pane in client.panes()]
        scan = client.scan_row_panes(record, [dict(pane) for pane in panes])
        found = scan.found
        unknown = {item.pane for item in scan.unknown}
    else:
        panes = evidence.panes
        found = evidence.scan.found
        unknown = {item.pane for item in evidence.scan.unknown}
    decoded: dict[str, set[str]] = {}
    if isinstance(reference, StaffLaunchReference):
        matches = found.get(reference.id, ())
    else:
        decoded = {str(pane["pane_id"]): native_sessions(client, pane) for pane in panes
                   if str(pane["pane_id"]) not in unknown}
        matches = [pane for pane in panes if reference.session in decoded.get(str(pane["pane_id"]), set())]
    if matches:
        return [dict(pane) for pane in matches]
    retained = {pane for pane, entry in entries.items() if launch_reference(entry, record) == reference
                or isinstance(reference, NativeLaunchReference) and entry.get("session_id") == reference.session}
    occupied = {str(pane["pane_id"]) for matches in found.values() for pane in matches}
    candidates = [pane for pane in panes
                  if str(pane["pane_id"]) in retained and str(pane["pane_id"]) not in occupied
                  and (owner is None or base_kind(owner.kind) != "worker" or str(pane["pane_id"]) not in unknown)]
    retained_matches: list[dict[str, object]] = []
    for pane in candidates:
        identity = str(pane["pane_id"])
        try:
            if identity in unknown:
                matches_retained = _retained_shell(client, pane, strict=strict_retained_reads)
            elif owner is not None:
                matches_retained = _retained_native_owner(client, pane, owner, record)
            else:
                matches_retained = not decoded[identity]
        except (herdr_types.HerdrFailure, OSError, ValueError) as error:
            if strict_retained_reads:
                raise PaneProcessUnreadable(f"{identity}: {error}") from error
            continue
        if matches_retained:
            retained_matches.append(dict(pane))
    return sorted(retained_matches, key=lambda pane: entries[str(pane["pane_id"])]["written_at"], reverse=True)[:1]


@dataclass(frozen=True)
class ProvedPaneConversation:
    identity: str
    kind: Literal["claude", "codex"]
    pid: int


class NoForegroundConversation(Enum):
    FOUND = "no foreground conversation"


class NativePaneReader(Protocol):
    def foreground_pane_conversation(
        self, info: object, pane: Mapping[str, object],
    ) -> ProvedPaneConversation | NoForegroundConversation: ...
    def shared_session(self) -> str: ...
    def Herdr(self, session: str) -> NativePaneServer: ...


class NativeKindPanes(Protocol):
    def reported_panes(self, identity: str) -> Sequence[Mapping[str, object]]: ...
    def process_info(self, pane: str) -> object: ...
    def session_liveness(self, identity: str
                         ) -> sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown: ...


_native_kind_panes: ContextVar[NativeKindPanes | None] = ContextVar("native_kind_panes", default=None)


@contextmanager
def observed_kind_panes(panes: NativeKindPanes) -> Generator[None]:
    """Use the move's pane reports for backend detection."""
    token = _native_kind_panes.set(panes)
    try:
        yield
    finally:
        _native_kind_panes.reset(token)


def native_sessions(client: NativePaneServer, pane: Mapping[str, object]) -> set[str]:
    return _native_sessions(_process_info(client, pane), pane)


def _process_info(client: NativePaneServer, pane: Mapping[str, object]) -> dict[str, object]:
    info = client.result("pane", "process-info", "--pane", str(pane["pane_id"])).get("process_info")
    if not isinstance(info, dict):
        raise ValueError("expected pane process information")
    process = cast(dict[str, object], info)
    pids = (process.get("shell_pid"), process.get("foreground_process_group_id"))
    if any(isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 for pid in pids):
        raise ValueError("expected positive pane process ids")
    return process


def _native_sessions(info: dict[str, object], pane: Mapping[str, object]) -> set[str]:
    reader = cast(NativePaneReader, cast(object, import_module("scripts.herdr.herdr")))
    conversation = reader.foreground_pane_conversation(info, pane)
    return {conversation.identity} if isinstance(conversation, ProvedPaneConversation) else set()


def _retained_shell(client: NativePaneServer, pane: Mapping[str, object], *, strict: bool) -> bool:
    """Refresh a retained unknown pane once after its agent can exit."""
    info = _process_info(client, pane)
    at_shell = info["foreground_process_group_id"] == info["shell_pid"]
    if strict or at_shell:
        return not _native_sessions(info, pane) and at_shell
    return False


def _retained_native_owner(client: NativePaneServer, pane: Mapping[str, object],
                           owner: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    """Keep readable retained panes unless another staffed owner runs there."""
    return all(current is None or current.id == owner.id
               for identity in native_sessions(client, pane)
               for current in (record.by_member_reference(identity),))


def current_launch(entry: PaneLaunch, record: staff.StaffSnapshot, *, proved_kind: staff.NativeFamily | None = None) -> CurrentLaunch:
    """Combine retained launch options with the current staff facts."""
    reference = launch_reference(entry, record)
    if isinstance(reference, NativeLaunchReference):
        if "session_id" not in entry:
            raise ValueError(f"{reference.session}: staff member is unavailable")
        from scripts.worktree.worktree_records import resolve_saved_path

        current = cast(CurrentLaunch, entry.copy())
        current["cwd"] = str(resolve_saved_path(Path(current["cwd"])))
        return current
    owner = record.by_id(reference.id)
    if owner is None:
        raise ValueError(f"{reference.id}: staff member is unavailable")
    launch_folder = cast(Callable[[staff.StaffRow, staff.StaffSnapshot], tuple[str, Path]],
        import_module("scripts.agents.shutdown_record").launch_folder)
    try:
        folder = launch_folder(owner, record)[1]
    except staff.StaffUnreadable as error:
        raise ValueError(str(error)) from error
    current = cast(CurrentLaunch, entry.copy())
    current.update(staff_id=owner.id, session_id=owner.current_session, name=owner.name,
                   cwd=str(folder), kind=proved_kind or agent_kind(entry, record=record))
    if isinstance(owner.home, staff.SessionHome):
        current["config_dir"] = str(owner.home.path)
    else:
        _ = current.pop("config_dir", None)
    return current


def retained_launch(entry: PaneLaunch, record: staff.StaffSnapshot) -> PaneLaunch:
    """Keep one staff reference or the unstaffed native launch facts."""
    reference = launch_reference(entry, record)
    if isinstance(reference, NativeLaunchReference) and "staff_id" not in entry:
        return entry.copy()
    retained = {field: value for field, value in entry.items()
                if field not in {"session_id", "name", "cwd", "kind", "config_dir"}}
    retained["staff_id"] = reference.id if isinstance(reference, StaffLaunchReference) else reference_id(entry)
    return cast(StaffPaneLaunch, cast(object, retained))


def native_kind(row: staff.StaffRow) -> str:
    """Read the current backend from its proved pane owner or process registry."""
    reader = cast(NativePaneReader, cast(object, import_module("scripts.herdr.herdr")))
    observed = _native_kind_panes.get()
    try:
        if observed is None:
            client = reader.Herdr(reader.shared_session())
            panes = client.panes()

            def process_info(pane: str) -> object:
                return client.result("pane", "process-info", "--pane", pane).get("process_info")

            read_process = process_info
        else:
            panes = observed.reported_panes(row.current_session)
            read_process = observed.process_info
        for pane in panes:
            report = pane.get("agent_session")
            identity = pane.get("session_id", cast(dict[str, object], report).get("value") if isinstance(report, dict) else "")
            if identity != row.current_session:
                continue
            conversation = reader.foreground_pane_conversation(read_process(str(pane["pane_id"])), pane)
            if isinstance(conversation, ProvedPaneConversation) and conversation.identity == row.current_session:
                return conversation.kind
    except (OSError, ValueError, herdr_types.HerdrFailure):
        pass
    live = (sessions.session_liveness(row.current_session) if observed is None
            else observed.session_liveness(row.current_session))
    if isinstance(live, sessions.LiveSessionProcess):
        try:
            if pane_reader.codex_resume_thread(live.pid) == row.current_session:
                return "codex"
        except (OSError, ValueError):
            pass
        return "claude"
    return ""


def current_kind(row: staff.StaffRow) -> Literal["claude", "codex"]:
    """Read the live backend first, then the current session's transcript."""
    family = native_kind(row)
    if family in ("claude", "codex"):
        return family
    from scripts.lib.transcripts import codex_transcript_homes, transcript_paths

    extra_homes = (row.home.path,) if isinstance(row.home, staff.SessionHome) else ()
    if any(transcript_paths(home / folder, f"**/*{row.current_session}.jsonl")
           for home in codex_transcript_homes(extra_homes) for folder in ("sessions", "archived_sessions")):
        return "codex"
    if (isinstance(row.home, staff.SessionHome) and
            transcript_paths(row.home.path / "projects", f"*/{row.current_session}.jsonl")) or sessions.transcript_locations(row.current_session):
        return "claude"
    reader = cast(Callable[[str], object], import_module("scripts.herdr.herdr").read_conversation)
    family = cast(str, getattr(reader(str(row.current_session)), "kind", ""))
    if family in ("claude", "codex"):
        return family
    raise ValueError(f"{row.name}: current backend is unavailable")


def config_home(entry: Mapping[str, object], *, record: staff.StaffSnapshot | None = None) -> staff.SessionHome | staff.HomeUnknown:
    """Read a staffed session's home, or an unstaffed launch's config folder."""
    if record is None:
        try:
            record = staff.local_snapshot()
        except staff.StaffAbsent:
            record = staff.StaffSnapshot(())
        except staff.StaffUnreadable:
            return staff.HomeUnknown()
    reference = launch_reference(entry, record)
    if isinstance(reference, StaffLaunchReference):
        owner = record.by_id(reference.id)
        if owner is not None:
            return owner.home
    directory = entry.get("config_dir", "")
    return staff.SessionHome(Path(directory)) if isinstance(directory, str) and directory else staff.HomeUnknown()


def _record_home(entry: CurrentLaunch, environment: Mapping[str, str]) -> CurrentLaunch:
    """Publish the pane's home through the staff writer when membership exists."""
    try:
        record = staff.initial_snapshot()
        reference = launch_reference(entry, record)
        row = record.by_id(reference.id) if isinstance(reference, StaffLaunchReference) else None
        if row is None:
            return entry
        current = entry.copy()
        current["staff_id"] = row.id
        if row.kind == "session":
            retain_implicit_claude_home(current, environment)
        directory = current.pop("config_dir", "")
        if directory:
            home = staff.SessionHome(Path(directory).absolute())
            if row.home != home:
                _ = staff.set_home(row.id, home)
        return current
    except (staff.StaffUnreadable, staff.StaffNotFound) as error:
        print(f"anomaly: {entry.get('session_id', entry.get('staff_id', ''))}: pane home is unavailable: {error}", file=sys.stderr)
        return entry


def staff_admitted(row: staff.StaffRow) -> staff.StaffRow:
    """Complete pane publication after the first native identity admission."""
    try:
        publication = newest_publication(record_directory(), (row.current_session,))
        if publication is not None and "config_dir" in publication.entry:
            entry = cast(CurrentLaunch, publication.entry)
            write(publication.path, _record_home(entry, entry["environment"]), sources=tuple(publication.path.parent.glob("*.json")))
            return staff.by_id(row.id) or row
    except (OSError, ValueError, staff.StaffNotFound) as error:
        print(f"anomaly: {row.id}: pane publication is unavailable: {error}", file=sys.stderr)
    return row


def read(path: Path) -> dict[str, PaneLaunch]:
    try:
        return cast(dict[str, PaneLaunch], read_entries(path))
    except (OSError, ValueError):
        return {}


class StaffSnapshotRead(Enum):
    CURRENT = "read the current staff snapshot"


def agent_kind(entry: PaneLaunch, *, record: staff.StaffSnapshot | StaffSnapshotRead = StaffSnapshotRead.CURRENT) -> Literal["claude", "codex"]:
    """Read the current backend for staff or the saved backend for an unstaffed session."""
    record = staff.initial_snapshot() if isinstance(record, StaffSnapshotRead) else record
    reference = launch_reference(entry, record)
    if isinstance(reference, StaffLaunchReference):
        owner = record.by_id(reference.id)
        if owner is None:
            raise ValueError(f"{reference.id}: staff member is unavailable")
        return current_kind(owner)
    return saved_kind(cast(NativePaneLaunch, entry))


def read_valid_entries(path: Path, *, record: staff.StaffSnapshot | None = None) -> dict[str, PaneLaunch]:
    """Keep usable evidence for a readout without losing a damaged entry's siblings."""
    valid: dict[str, PaneLaunch] = {}
    required_strings = frozenset({"session_id", "written_at"})
    if record is None:
        try:
            record = staff.local_snapshot()
        except staff.StaffUnreadable:
            record = staff.StaffSnapshot(())
    for pane, value in read_entries(path).items():
        try:
            entry = validate_pane_launch(path, pane, value, required_strings=required_strings)
            if "config_dir" in entry or isinstance(launch_reference(entry, record), StaffLaunchReference):
                valid[pane] = entry
        except ValueError:
            continue
    return valid


def matching_launch(entries: Mapping[str, PaneLaunch], place: HerdrPlace, session_id: str) -> PaneLaunch | None:
    record = staff.initial_snapshot()
    owner = record.by_member_reference(session_id)
    entry = entries.get(place.pane)
    if owner is not None:
        reference = StaffLaunchReference(owner.id)
        if entry is not None and launch_reference(entry, record) != reference:
            return None
        return max((entry for entry in entries.values() if launch_reference(entry, record) == reference),
                   key=lambda entry: entry["written_at"], default=None)
    if entry is None or entry.get("pane_id") != place.pane or entry.get("session_id") != session_id:
        return None
    return entry


class StaffLabelsRead(Enum):
    PENDING = "pending"
    UNAVAILABLE = "unavailable"


class RecordedLabels:
    """Resolve process labels from the staff record without pane records."""

    def __init__(self, membership: StaffLabels | StaffLabelsRead = StaffLabelsRead.PENDING) -> None:
        self.membership: StaffLabels | StaffLabelsRead = membership

    def resolve(self, pid: int, environment: Mapping[str, str]) -> dict[str, str]:
        values = legacy_identity.without_legacy_identity(environment)
        record = sessions.read_session(sessions.sessions_dir() / f"{pid}.json")
        if (isinstance(record, sessions.UnreadableSessionRecord) or record["pid"] != pid
                or not sessions.running_session(record)):
            return values
        if self.membership is StaffLabelsRead.PENDING:
            from scripts.production.session_labels import StaffLabels

            try:
                self.membership = StaffLabels.read()
            except (staff.StaffUnreadable, OSError, ValueError):
                self.membership = StaffLabelsRead.UNAVAILABLE
        if not isinstance(self.membership, StaffLabelsRead):
            values = self.membership.environment(values, record["sessionId"])
        return values


@contextmanager
def locked(path: Path) -> Generator[None]:
    """Hold the lock for one retained launch file."""
    with pane_publication_lock(path.parent):
        with open(path.parent / f".{path.stem}.lock", "w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def without_staff_labels(entry: PaneLaunch) -> PaneLaunch:
    """Keep pane observations without saved staff labels."""
    current = entry.copy()
    current["environment"] = {key: value for key, value in
        legacy_identity.without_legacy_identity(entry["environment"]).items()
        if key not in {"CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"}}
    return current


class StopPublicationAction(Enum):
    SEED = "record the live process before stop"
    END = "mark the launch ended during stop"


@dataclass(frozen=True)
class StopPublicationEdit:
    pane: str
    action: StopPublicationAction


@dataclass(frozen=True)
class UnpublishedStopPane:
    """The stop writer has no previous publication for this pane."""


type StopPublicationCapture = Callable[[Path, StopPublicationEdit, PaneLaunch | UnpublishedStopPane, PaneLaunch], bool]
_stop_publication_capture: ContextVar[StopPublicationCapture | None] = ContextVar("stop_publication_capture", default=None)
_stop_publication_edit: ContextVar[StopPublicationEdit | None] = ContextVar("stop_publication_edit", default=None)


@contextmanager
def capture_stop_publications(capture: StopPublicationCapture) -> Generator[None]:
    """Approve and record the stop writer's exact value before publication."""
    token = _stop_publication_capture.set(capture)
    try:
        yield
    finally:
        _stop_publication_capture.reset(token)


@contextmanager
def stop_publication_edit(pane: str, action: StopPublicationAction) -> Generator[None]:
    if _stop_publication_capture.get() is None:
        yield
        return
    token = _stop_publication_edit.set(StopPublicationEdit(pane, action))
    try:
        yield
    finally:
        _stop_publication_edit.reset(token)


def save(path: Path, entries: dict[str, PaneLaunch], *,
         record: staff.StaffSnapshot | StaffSnapshotRead = StaffSnapshotRead.CURRENT) -> None:
    """Publish one retained launch file through the atomic writer."""
    if isinstance(record, StaffSnapshotRead) and any("staff_id" not in entry for entry in entries.values()):
        record = staff.initial_snapshot()
    if isinstance(record, StaffSnapshotRead):
        record = staff.StaffSnapshot(())
    entries = {pane: retained_launch(entry, record) for pane, entry in entries.items()}
    with pane_publication_lock(path.parent):
        capture, edit = _stop_publication_capture.get(), _stop_publication_edit.get()
        if capture is not None and edit is not None:
            current = read_strict(path)
            previous = current.get(edit.pane, UnpublishedStopPane())
            replacement = entries[edit.pane].copy()
            # A resume can clear the ended mark without changing the launch time.
            replacement["retirement_write_id"] = uuid4().hex
            if not capture(path, edit, previous, replacement):
                return
            current[edit.pane] = replacement
            entries = current
        atomic_file.write_text_atomic(path, json.dumps(entries, indent=2, sort_keys=True) + "\n")


def write(path: Path, launch: PaneLaunch, *, sources: Sequence[Path] = ()) -> None:
    """Persist pane observations with the fixed staff reference."""
    native_session = launch.get("session_id", "")
    try:
        membership = staff.initial_snapshot()
        reference = launch_reference(launch, membership)
        owner = membership.by_id(reference.id) if isinstance(reference, StaffLaunchReference) else None
    except (staff.StaffUnreadable, OSError, ValueError):
        membership = staff.StaffSnapshot(())
        owner = None
    with locked(path):
        if owner is not None and base_kind(owner.kind) == "producer":
            if _stop_publication_capture.get() is not None and _stop_publication_edit.get() is not None:
                return
            request = process_producer_launch_request(owner.id)
            if isinstance(request, ProducerLaunchRequest) and request.session != native_session:
                if development_roles.is_test_kind(owner.kind) and isinstance(request.settings, models_registry.LaunchSettings):
                    raise ValueError("producer start expectation names another conversation")
                request = ProducerLaunchFromStaff.CURRENT
            _publish_producer(path, launch, owner, membership, sources, request)
            return
        launch = retained_launch(launch, membership)
        entries = read(path)
        if entries.get(launch["pane_id"]) == launch:
            return
        entries[launch["pane_id"]] = launch
        save(path, entries, record=membership)


def _publish_producer(path: Path, launch: PaneLaunch, owner: staff.StaffRow,
                      membership: staff.StaffSnapshot, sources: Sequence[Path],
                      request: ProducerLaunchRequest | ProducerLaunchFromStaff) -> None:
    """Commit the producer binding. Keep open prior bindings unless another native owner holds the pane."""
    paths = sorted({path.absolute(), *(source.absolute() for source in sources)})
    if any(source.parent != path.absolute().parent for source in paths):
        raise ValueError("producer publication paths must share the record directory")
    records = {source: read_strict(source) for source in paths}
    previous = [entry for entries in records.values() for entry in entries.values()
                if launch_reference(entry, membership) == StaffLaunchReference(owner.id)]
    newest = max(previous, key=lambda entry: entry["written_at"], default=None)
    if newest is not None and newest.get("producer_binding", False):
        if newest == retained_launch(launch, membership) or launch["written_at"] < newest["written_at"]:
            return
        if (newest["pane_id"] != launch["pane_id"] and launch["written_at"] == newest["written_at"]):
            raise ValueError("producer publication is older than its current binding")
    test_role = development_roles.is_test_kind(owner.kind)
    pid, generation = launch.get("pid"), launch.get("proc_start", "")
    if not isinstance(pid, int) or isinstance(pid, bool) or not generation:
        if test_role and isinstance(request, ProducerLaunchRequest) and isinstance(request.settings, models_registry.LaunchSettings):
            raise ValueError("producer publication has no native process evidence")
        if previous:
            current = records[path.absolute()].get(launch["pane_id"])
            if current is None or current.get("producer_binding", False):
                return
            if launch_reference(current, membership) != StaffLaunchReference(owner.id):
                return
        records[path.absolute()][launch["pane_id"]] = launch
        save(path, records[path.absolute()], record=membership)
        return
    observed_launch = (current_launch(launch, membership) if "session_id" not in launch
                       else cast(CurrentLaunch, launch))
    observed = pane_reader.native_process(pid, saved_kind(observed_launch))
    if (observed.current_identity != owner.current_session or observed.started != generation
            or observed.environment.get("HERDR_PANE_ID") != launch["pane_id"]
            or observed.environment.get("HERDR_SESSION", "default") != path.stem):
        raise ValueError("producer publication does not match the current process")
    expected = observed_launch.copy()
    expected["session_id"] = owner.id
    configuration = _producer_publication_configuration.get()
    if isinstance(configuration, ProducerProfileStop):
        if (configuration.member, configuration.session) != (owner.id, owner.current_session):
            raise ValueError("producer stop names another conversation")
        expected["kind"] = configuration.kind
    elif test_role and isinstance(request, ProducerLaunchRequest):
        expected["kind"] = request.kind
    else:
        expected["kind"] = models_registry.producer_launch_settings(
            name=owner.name, staff_id=owner.id, kind=owner.kind, configuration=configuration).kind
    if isinstance(request, ProducerLaunchRequest):
        if request.member != owner.id or request.session != owner.current_session:
            raise ValueError("producer start expectation names another conversation")
        expected["cwd"] = str(request.folder)
        if request.kind != saved_kind(observed_launch):
            raise ValueError("producer publication uses another backend")
        variable = "CODEX_HOME" if saved_kind(observed_launch) == "codex" else "CLAUDE_CONFIG_DIR"
        process_home = Path(observed.environment.get(variable) or Path.home() / (".codex" if saved_kind(observed_launch) == "codex" else ".claude"))
        if process_home.resolve() != request.home.resolve():
            raise ValueError("producer publication uses another account")
        if test_role and isinstance(request.settings, models_registry.LaunchSettings):
            if not request.revision or request.settings.kind != request.kind:
                raise ValueError("producer publication has no bound profile revision")
            if request.profile_check is ProducerProfileCheck.LIVE_ADOPTION:
                client = cast(Callable[[str], NativePaneServer], import_module("scripts.herdr.herdr").Herdr)(path.stem)
                verify_adoption = cast(Callable[[NativePaneServer, CurrentLaunch, models_registry.LaunchSettings, Path], None],
                                       import_module("scripts.agents.stop_resume").verify_producer_conversation)
                verify_adoption(client, observed_launch, request.settings, request.home)
            elif request.profile_check is ProducerProfileCheck.LIVE_TRANSFER:
                client = cast(Callable[[str], NativePaneServer], import_module("scripts.herdr.herdr").Herdr)(path.stem)
                verify = cast(Callable[[NativePaneServer, str, str, models_registry.LaunchSettings], None],
                              import_module("scripts.agents.set_model").verify_live_pane_profile)
                verify(client, launch["pane_id"], owner.current_session, request.settings)
            else:
                reader = cast(NativeProfileReader, cast(object, import_module("scripts.agents.pane_record")))
                reader.verify_native_profile(request.settings, reader.process_arguments(pid),
                                             observed.environment, request.home)
        if test_role and isinstance(request.fork, ProducerForkReceipt):
            fork = request.fork
            if ((fork.clone_member, fork.clone_session, fork.pid, fork.started, fork.pane)
                    != (owner.id, owner.current_session, pid, generation, launch["pane_id"])):
                raise ValueError("producer publication does not match the fork receipt")
    elif isinstance(owner.worktree, staff.PresentWorktree):
        expected["cwd"] = str(owner.worktree.path)
    elif newest is not None:
        expected["cwd"] = current_launch(newest, membership)["cwd"]
    _usable_replacement(path, ResumeAttempt(launch["pane_id"], launch), observed_launch,
                        VerifiedResume(expected, frozenset({owner.id, owner.current_session}), membership), same_pane=False)
    place = pane_reader.herdr_place_of(pid)
    if isinstance(place, HerdrPlace):
        cast(Callable[[str, str], None], import_module("scripts.herdr.herdr").forget_pane_evidence)(place.session, place.pane)
    current = pane_reader.native_process(pid, saved_kind(observed_launch))
    if current.current_identity != observed.current_identity or current.started != generation:
        raise ValueError("producer process changed before publication")
    committed = retained_launch(launch, membership)
    committed["producer_binding"] = True
    if test_role and isinstance(request, ProducerLaunchRequest) and request.revision:
        committed["profile_revision"] = request.revision
    updates = {source: entries.copy() for source, entries in records.items()}
    for source, entries in records.items():
        prior = {pane for pane, entry in entries.items()
                 if launch_reference(entry, membership) == StaffLaunchReference(owner.id)
                 and (source != path.absolute() or pane != launch["pane_id"])}
        if not prior:
            continue
        try:
            client = cast(Callable[[str], NativePaneServer],
                          import_module("scripts.herdr.herdr").Herdr)(source.stem)
            present = {str(pane["pane_id"]): pane for pane in client.panes()}
        except (OSError, ValueError, herdr_types.HerdrFailure):
            continue
        dropped = prior - present.keys()
        for pane in prior & present.keys():
            try:
                identities = native_sessions(client, present[pane])
                if identities and all(current is not None and current.id != owner.id
                                      for identity in identities
                                      for current in (membership.by_member_reference(identity),)):
                    dropped.add(pane)
            except (OSError, ValueError, herdr_types.HerdrFailure):
                continue
        for pane in dropped:
            del updates[source][pane]
    updates[path.absolute()][launch["pane_id"]] = committed
    if test_role and isinstance(request, ProducerLaunchRequest) and isinstance(request.settings, models_registry.LaunchSettings):
        latest = staff.authority_snapshot()
        current_owner = latest.by_id(request.member)
        if (current_owner is None or current_owner.current_session != request.session
                or current_owner.ownership != owner.ownership
                or (isinstance(request.owner_generation, int) and
                    (not isinstance(current_owner.ownership, staff.RecordedOwnership)
                     or current_owner.ownership.generation != request.owner_generation))):
            raise ValueError("producer owner changed before publication")
        if isinstance(request.fork, ProducerForkReceipt):
            source = latest.by_id(request.fork.source_member)
            if (source is None or source.id == current_owner.id or source.current_session != request.fork.source_session
                    or current_owner.clone_of != staff.ProducerClone(source.id)):
                raise ValueError("producer fork source changed before publication")
        current = pane_reader.native_process(pid, saved_kind(observed_launch))
        if (current.current_identity != observed.current_identity or current.started != generation
                or current.environment != observed.environment):
            raise ValueError("producer process changed before publication")
    changed = {source: entries for source, entries in updates.items() if entries != records[source]}
    if len(changed) > 1:
        journal = path.parent / ".producer-publication"
        atomic_file.write_text_atomic(journal, json.dumps({source.name: entries for source, entries in changed.items()}))
        for source, entries in changed.items():
            save(source, entries, record=membership)
        journal.unlink()
    elif changed:
        source, entries = next(iter(changed.items()))
        save(source, entries, record=membership)


@dataclass(frozen=True)
class UnpublishedResume:
    """The resume attempt has no retained launch record."""


UNPUBLISHED_RESUME = UnpublishedResume()


@dataclass(frozen=True)
class ResumeAttempt:
    """The attempt's pane and its exact publication before completion."""

    pane_id: str
    publication: PaneLaunch | UnpublishedResume


@dataclass(frozen=True)
class VerifiedResume:
    """The caller proved the expected conversation in the attempt's pane."""

    expected: NativePaneLaunch
    references: frozenset[str]
    record: staff.StaffSnapshot | StaffSnapshotRead = StaffSnapshotRead.CURRENT
    proved_kind: staff.NativeFamily | None = None


@dataclass(frozen=True)
class FailedResume:
    """The attempt did not prove the expected conversation."""


@dataclass(frozen=True)
class PreparedAccountMove:
    """The target account has folder trust and must survive a failed start."""

    config_dir: Path
    account_environment: Mapping[str, str]


class ResumeRecord(Enum):
    SOURCE = "source record"


@dataclass(frozen=True)
class ResumeSourcePane:
    """The operation located this source pane before the replacement launch."""

    pane: str


class ResumeSourceAbsent(Enum):
    CURRENT = "the operation found no source pane"
    OTHER_OWNER = "another native owner holds the recorded pane"


def resume_attempt(path: Path, pane_id: str) -> ResumeAttempt:
    """Capture the exact publication before identity checks or cleanup."""
    entry = read_strict(path).get(pane_id)
    return ResumeAttempt(pane_id, entry if entry is not None else UnpublishedResume())


def _usable_replacement(path: Path, attempt: ResumeAttempt, entry: PaneLaunch,
                        proof: VerifiedResume, *, same_pane: bool) -> None:
    required = frozenset({"pane_id", "session_id", "cwd", "name", "model", "written_at"})
    validation = {field: value for field, value in entry.items() if field != "staff_id"} if "session_id" in entry else entry
    _ = validate_pane_launch(path, attempt.pane_id, validation, required_strings=required)
    expected = proof.expected
    if "session_id" not in entry:
        record = staff.initial_snapshot() if isinstance(proof.record, StaffSnapshotRead) else proof.record
        proved_kind = None
        if proof.proved_kind is not None and entry["staff_id"] == expected.get("staff_id"):
            owner = record.by_id(staff.StaffId(entry["staff_id"]))
            if owner is not None and owner.current_session == expected["session_id"]:
                proved_kind = proof.proved_kind
        entry = current_launch(entry, record, proved_kind=proved_kind)
    else:
        entry = cast(CurrentLaunch, entry)
    home, expected_home = config_home(entry), config_home(expected)
    home_changed = False
    if isinstance(home, staff.SessionHome) and isinstance(expected_home, staff.SessionHome):
        home_changed = home.path.resolve() != expected_home.path.resolve()
    else:
        print(f"anomaly: {attempt.pane_id}: session home is unknown; keep the selected account", file=sys.stderr)
    if (entry["pane_id"] != attempt.pane_id or entry["session_id"] not in proof.references
            or saved_kind(entry) != saved_kind(expected)
            or home_changed
            or Path(entry["cwd"]).resolve() != Path(expected["cwd"]).resolve()
            or not entry.get("flags_read", False)
            or (not same_pane and entry.get("ended", False))):
        raise ValueError(f"{attempt.pane_id}: replacement launch does not match the proved resume")


def retire_launch(path: Path, pane_id: str, original: PaneLaunch, *,
                  replacement: ResumeAttempt | UnpublishedResume = UNPUBLISHED_RESUME) -> None:
    """Remove the exact old publication after confirmed closure."""
    with locked(path):
        entries = read_strict(path)
        current = entries.get(pane_id)
        if current is None:
            return
        if current != original:
            raise ValueError(f"{pane_id}: retained launch changed before retirement")
        if (isinstance(replacement, ResumeAttempt) and not isinstance(replacement.publication, UnpublishedResume)
                and entries.get(replacement.pane_id) != replacement.publication):
            raise ValueError(f"{replacement.pane_id}: replacement launch changed before retirement")
        del entries[pane_id]
        save(path, entries, record=staff.StaffSnapshot(()))


@overload
def finish_restore(path: Path, original: PaneLaunch, attempt: ResumeAttempt,
                   outcome: PreparedAccountMove, *, close: Callable[[str], bool],
                   destination: Path | ResumeRecord = ResumeRecord.SOURCE,
                   close_source: Callable[[str], bool] | ResumeRecord = ResumeRecord.SOURCE,
                   source_pane: ResumeSourcePane | ResumeSourceAbsent | ResumeRecord = ResumeRecord.SOURCE) -> LaunchPublication: ...


@overload
def finish_restore(path: Path, original: PaneLaunch, attempt: ResumeAttempt,
                   outcome: VerifiedResume | FailedResume, *, close: Callable[[str], bool],
                   destination: Path | ResumeRecord = ResumeRecord.SOURCE,
                   close_source: Callable[[str], bool] | ResumeRecord = ResumeRecord.SOURCE,
                   source_pane: ResumeSourcePane | ResumeSourceAbsent | ResumeRecord = ResumeRecord.SOURCE) -> None: ...


def finish_restore(path: Path, original: PaneLaunch, attempt: ResumeAttempt,
                   outcome: VerifiedResume | FailedResume | PreparedAccountMove, *,
                   close: Callable[[str], bool],
                   destination: Path | ResumeRecord = ResumeRecord.SOURCE,
                   close_source: Callable[[str], bool] | ResumeRecord = ResumeRecord.SOURCE,
                   source_pane: ResumeSourcePane | ResumeSourceAbsent | ResumeRecord = ResumeRecord.SOURCE) -> LaunchPublication | None:
    """Keep one proved launch, or retire a failed attempt after confirmed closure.

    The close callback must confirm that the selected tab is closed.
    A same-pane resume keeps its pane on success and failure.
    """
    destination_path = destination if isinstance(destination, Path) else path
    source = source_pane.pane if isinstance(source_pane, ResumeSourcePane) else (
        original["pane_id"] if isinstance(source_pane, ResumeRecord) else "")
    same_pane = path == destination_path and source == attempt.pane_id
    if isinstance(outcome, PreparedAccountMove):
        if not same_pane:
            raise ValueError("an account move requires its original retained pane")
        with locked(path):
            entries = read_strict(path)
            if entries.get(original["pane_id"]) != original or attempt.publication != original:
                raise ValueError(f"{original['pane_id']}: retained launch changed before the account move")
            prepared = original.copy()
            if "config_dir" in original:
                prepared = cast(NativePaneLaunch, prepared)
                prepared["config_dir"] = str(outcome.config_dir)
                prepared["environment"] = {**original["environment"], **outcome.account_environment}
            if prepared != original:
                entries[original["pane_id"]] = prepared
                save(path, entries)
            return LaunchPublication(path, prepared)
    if isinstance(outcome, FailedResume):
        if same_pane:
            return
        committed = read(destination_path).get(attempt.pane_id)
        if committed is not None and committed.get("producer_binding", False):
            return
        if close(attempt.pane_id) is not True:
            return
        if not isinstance(attempt.publication, UnpublishedResume):
            retire_launch(destination_path, attempt.pane_id, attempt.publication,
                           replacement=ResumeAttempt(attempt.pane_id, UnpublishedResume()))
        return
    try:
        with locked(destination_path):
            entries = read_strict(destination_path)
            replacement = entries.get(attempt.pane_id)
            if replacement is None:
                raise ValueError(f"{attempt.pane_id}: replacement launch was not published; would delete the only resume record")
            _usable_replacement(destination_path, attempt, replacement, outcome, same_pane=same_pane)
            if same_pane:
                if replacement.get("ended", False):
                    replacement["ended"] = False
                    save(destination_path, entries)
                return
            source_entry = read_strict(path).get(original["pane_id"])
            if source_entry is None and replacement.get("producer_binding", False):
                retained = ResumeAttempt(attempt.pane_id, replacement.copy())
            elif source_entry != original:
                raise ValueError(f"{original['pane_id']}: retained launch changed before replacement")
            else:
                retained = ResumeAttempt(attempt.pane_id, replacement.copy())
    except (OSError, ValueError):
        committed = read(destination_path).get(attempt.pane_id)
        if committed is None or not committed.get("producer_binding", False):
            finish_restore(path, original, attempt, FailedResume(), close=close, destination=destination_path,
                           source_pane=source_pane)
        raise
    source_close = close if isinstance(close_source, ResumeRecord) else close_source
    if source_pane is not ResumeSourceAbsent.OTHER_OWNER and (not source or source_close(source) is not True):
        return
    if destination_path == path:
        retire_launch(path, original["pane_id"], original, replacement=retained)
    else:
        retire_launch(path, original["pane_id"], original)


def launch(pane_id: str, session_id: str, cwd: str, environment: Mapping[str, str],
           arguments: LaunchArguments, *, kind: Literal["claude", "codex"] = "claude") -> CurrentLaunch:
    config_dir = (environment.get("CODEX_HOME") or str(Path.home() / ".codex") if kind == "codex"
                  else environment.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude"))
    parsed = parse_claude_arguments(arguments)
    entry: CurrentLaunch = {
        "kind": kind,
        "pane_id": pane_id,
        "session_id": session_id,
        "config_dir": config_dir,
        "cwd": cwd,
        "name": parsed.value(NAME_FLAGS),
        "model": parsed.value(MODEL_FLAGS),
        "remote_control": any(argument.partition("=")[0] == "--remote-control" for argument in arguments),
        "environment": {key: value for key, value in sorted(environment.items())
                        if key in KEPT_NAMES},
        "flags_read": bool(arguments),
        "ended": False,
        "written_at": datetime.now(timezone.utc).isoformat(),
    }
    if environment.get(BERTH_BOUND_ENV) == "1" and environment.get("UNIT_RUN_DIR"):
        entry["environment"].update({BERTH_BOUND_ENV: "1", "UNIT_RUN_DIR": environment["UNIT_RUN_DIR"]})
    if kind == "codex":
        from scripts.agents import codex_status_line

        policy: list[str] = []
        options = iter(arguments[1:])
        for argument in options:
            if argument == "--":
                break
            option, equals, value = argument.partition("=")
            if option in {"--sandbox", "--ask-for-approval", "-c"}:
                value = value if equals else next(options, "")
                # The next launch makes these settings for its own folder.
                if option != "-c" or value.partition("=")[0] not in ("projects", codex_status_line.SETTING):
                    policy.extend((option, value))
        entry["codex_policy"] = policy
    return _record_home(entry, environment)
