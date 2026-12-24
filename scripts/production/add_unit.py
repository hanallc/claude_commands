#!/usr/bin/env python3
"""Add one unit to a running production, with restartable launch steps."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass


import argparse
import json
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, chdir, contextmanager, nullcontext
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, TypedDict, cast, override
from uuid import uuid4

from scripts.production import development_roles, production_log, staff, unit_lookup, staff_sources, unit_config, session_staff
from scripts.herdr import herdr_types
from scripts.herdr import pane_launch
from scripts.herdr import pane_reader, herdr
from scripts.agents import code_mode, member_launch, pane_record, producer_creation, remote
from scripts.lib import autocompact, build_folders, codex_models_cache, conf, git_exclude, land_main, main_publish, models_registry, registry_rows
from scripts.worktree import worktree_records, worktrees

SCRIPTS = Path(__file__).resolve().parents[1]
from scripts.message import sessions
from scripts.production import unit_names
from scripts.production.production_admission import pilot_intent_locator, unit_git_dir
from scripts.production.production_doc import (
    EnrolledPaths, LegacyProduction, Production, ProductionPathsError, Refusal,
    read_production, resolve_production_paths,
)

from scripts.lib.atomic_file import create_text_atomic, write_text_atomic
from scripts.production.staff_sources import ensure_staff_showrunner as ensure_staff_showrunner

if TYPE_CHECKING:
    from scripts.accounts.accounts import ClaudeLaunchAccount, CodexWorkersAccount, SelectableCodexAccount


class ProductionPlanRequired(NamedTuple):
    """The launch needs a plan with a Production header."""


class ExistingConversationPlan(NamedTuple):
    """An existing director resumes with its own recorded plan, even after condensation."""


class PlanGiven(NamedTuple):
    path: Path


class BriefGiven(NamedTuple):
    words: str
    stub: Path


class Standby(NamedTuple):
    # A permanent unit is a standby unit that wrap never retires.
    permanent: bool = False


class NewSession(NamedTuple):
    pass


class ResumeStoppedSession(NamedTuple):
    """The caller expects no process to be running on the conversation."""


class AttachRunningSession(NamedTuple):
    """The caller requests a safe shutdown before the conversation becomes a unit."""


class ResumedSession(NamedTuple):
    session_id: str
    cwd: Path
    handoff: ResumeStoppedSession | AttachRunningSession = ResumeStoppedSession()


class NoSessionHandoff(NamedTuple):
    pass


class RunningSessionHandoff(NamedTuple):
    session_id: str
    pid: int
    proc_start: str
    login: str


class StoppedSessionHandoff(NamedTuple):
    """The session stop completed; its old identity and registry are clear."""

    source: RunningSessionHandoff

    @property
    def session_id(self) -> str:
        return self.source.session_id


class DefaultEffort(NamedTuple):
    pass


class Effort(NamedTuple):
    value: str


class DirectorAgent(NamedTuple):
    model: str
    effort: DefaultEffort | Effort
    configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration = (
        models_registry.FreshLaunchConfiguration())


class OmittedCell(NamedTuple):
    pass


class SuppliedCell(NamedTuple):
    value: str


class NoUnitRow(NamedTuple):
    """The unit has no .unit.toml yet: this launch admits it."""


class ExistingUnitRow(NamedTuple):
    """An admitted unit: its staff worktree, the branch there and its .unit.toml plan."""

    plan: str
    worktree: Path
    branch: str


class OrdinaryLaunch(NamedTuple):
    """Launch through the add_unit command."""


class UnitCast(NamedTuple):
    tab: str
    pane: str
    account: str
    settings: models_registry.LaunchSettings
    model_row: Callable[[str], registry_rows.RowChange]
    save_profile: Callable[[models_registry.ConditionalProfileRows], models_registry.LaunchModelConfiguration]
    launch: herdr.ForegroundLaunch | herdr.StoppedConversation
    dry_run: bool
    path: Path
    saved: dict[str, object]
    home: Path
    terminal: str
    close_source: Callable[[str], None]


type LaunchSource = OrdinaryLaunch | UnitCast
ORDINARY_LAUNCH = OrdinaryLaunch()


class UnitIdentity(NamedTuple):
    unit: str
    # The name the session is launched under. It is not recorded: the user may rename the session.
    session: str


@dataclass(frozen=True, kw_only=True)
class UnitLaunchConfiguration:
    production: Production
    branch: str
    worktree: Path
    plan: PlanGiven | BriefGiven | Standby
    port: OmittedCell | SuppliedCell
    session: NewSession | ResumedSession
    timeout: float
    responsibilities: tuple[str, ...] = ()
    unit_type: staff.UnitType = "direct"
    allow_namesakes: bool = False
    source: LaunchSource = ORDINARY_LAUNCH
    unit_kind: staff.Kind | None = None
    code_mode: staff.CodeMode | staff.NoCodeMode = field(default_factory=staff.NoCodeMode)

    @property
    def opening(self) -> Path:
        return opening_record(self.production, self.unit_id, unit_kind=self.unit_kind)

    @property
    def plan_path(self) -> Path:
        if isinstance(self.plan, PlanGiven):
            return self.plan.path
        if isinstance(self.plan, BriefGiven):
            return self.plan.stub
        raise ValueError("standby has no plan path")

    @property
    def plan_cell(self) -> str:
        if isinstance(self.plan, Standby):
            return "permanent" if self.plan.permanent else "standby"
        return self.plan_path.as_posix()

    @property
    def mode_name(self) -> str:
        if isinstance(self.plan, PlanGiven):
            return "plan"
        return "brief" if isinstance(self.plan, BriefGiven) else self.plan_cell

    @property
    def unit_id(self) -> str:
        raise NotImplementedError

    @property
    def session_cwd(self) -> Path:
        """Where the session runs: a resumed one where its transcript lives, a new one in the worktree."""
        if isinstance(self.session, ResumedSession):
            return self.session.cwd
        return self.worktree


@dataclass(frozen=True, kw_only=True)
class RequestedUnitLaunch(UnitLaunchConfiguration):
    requested_name: str
    unit: str

    @property
    @override
    def unit_id(self) -> str:
        return self.unit


@dataclass(frozen=True, kw_only=True)
class UnitLaunch(UnitLaunchConfiguration):
    identity: UnitIdentity

    @property
    @override
    def unit_id(self) -> str:
        return self.identity.unit


class NoPlanTransition(NamedTuple):
    """The launch keeps its mode or adopts an existing conversation."""


class BriefToPlanTransition(NamedTuple):
    """The launch replaces a brief and must record plan mode."""


class ReadyToLaunch(NamedTuple):
    launch: UnitLaunch
    row: NoUnitRow | ExistingUnitRow
    director: DirectorAgent
    handoff: NoSessionHandoff | RunningSessionHandoff = NoSessionHandoff()
    plan_transition: NoPlanTransition | BriefToPlanTransition = NoPlanTransition()


@dataclass(frozen=True)
class LabeledSessionFound:
    """The unit has a session with its native runtime identity."""

    unit: unit_lookup.LabeledSession


@dataclass(frozen=True)
class NoLabeledSession:
    """No observed session has the requested unit identity."""


def git(production: Production, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(production.checkout), *args], text=True,
                          capture_output=True, check=check)


def require_merge_branch(production: Production) -> None:
    """Require the parent checkout on its merge branch before any change."""
    branch = git(production, "branch", "--show-current").stdout.strip()
    if branch != production.merge_branch:
        raise Refusal(f"The production checkout is not on {production.merge_branch}")


def relative_plan(production: Production, raw: str) -> Path:
    path = Path(raw).expanduser()
    resolved = (path if path.is_absolute() else production.checkout / path).resolve()
    if resolved.is_relative_to(production.checkout):
        return resolved.relative_to(production.checkout)
    if not path.is_absolute():
        raise Refusal("the plan must be inside the production checkout")
    if not path.is_file():
        raise Refusal(f"Missing plan file: {path}")
    return path


def document_paths(production: Production) -> EnrolledPaths | LegacyProduction:
    try:
        return resolve_production_paths(production.doc)
    except ProductionPathsError as error:
        raise Refusal(str(error)) from error


def require_serving_merge_unit(production: Production, unit_type: staff.UnitType,
                               paths: EnrolledPaths | LegacyProduction) -> None:
    """Require an existing merge unit before an enrolled production adds another unit."""
    if (unit_type != "merge" and isinstance(paths, EnrolledPaths)
            and staff.serving_merge_unit(production.owner.id) is None):
        raise Refusal(f"{production.name}: add a merge unit before adding other units")


def stub_plan(production: Production, unit: str) -> Path:
    """Place the tracked brief beside the document's relative path."""
    name = unit_names.branch(production.name, unit_names.stem(unit))
    paths = document_paths(production)
    checkout = paths.main if isinstance(paths, EnrolledPaths) else production.checkout
    try:
        return production.doc.parent.relative_to(checkout) / f"{name}.md"
    except ValueError as error:
        raise Refusal(f"production doc must be inside {checkout}") from error


def require_unit_worktree(production: Production, worktree: Path, branch: str) -> None:
    """Keep a unit out of the showrunner checkout and the production merge branch."""
    if worktree.resolve() == production.checkout.resolve():
        raise Refusal(f"{worktree}: a unit cannot use the showrunner checkout")
    if branch == production.merge_branch:
        raise Refusal(f"{worktree}: a unit cannot use the production merge branch {branch}")


def default_worktree(production: Production, unit: str) -> Path:
    word = build_folders.repo_word(production.checkout)
    path = build_folders.worktree_path(word, unit, worktrees.UNIT_WORKTREE_NAME)
    legacy = path.with_name("director")
    if not os.path.lexists(path) and worktree_records.checkout_record(path) is None:
        if worktree_records.checkout_record(legacy) is not None:
            return legacy
    return path


def _unit_admission_kind(production: Production, name: str, record: staff.StaffSnapshot, native: str = "") -> staff.Kind:
    member = record.by_current_session(native) if native else None
    if member is not None and development_roles.base_kind(member.kind) == "unit":
        return member.kind
    members = record.find(parent=production.owner.id)
    for kind in ("unit", "test_unit"):
        if any(row.name == name and row.kind == kind for row in members):
            return kind
    return staff.admission_kind("unit", name, parent_kind=production.owner.kind)


def is_plan_path(remit: str) -> bool:
    """A remit with no space that contains a slash or ends in .md is a plan path. Other words are a brief."""
    return not any(character.isspace() for character in remit) and ("/" in remit or remit.endswith(".md"))


def recorded_plan(production: Production, name: str, record: staff.StaffSnapshot, session: str | None, *,
                  allow_namesakes: bool) -> PlanGiven | Standby:
    """Read the launch mode from the unit record. A unit with no record waits on standby."""
    member = checked_unit_member(production, name, record,
                                 identity=session_staff.LiveSession(session) if session is not None
                                 else session_staff.NO_SESSION,
                                 allow_namesakes=allow_namesakes)
    folder = default_worktree(production, name)
    if isinstance(member, staff_sources.MemberFound) and isinstance(member.row.worktree, staff.PresentWorktree):
        if session is not None and member.row.worktree.machine != remote.local_machine():
            raise Refusal(f"unit {name}: resume worktree is on {member.row.worktree.machine}")
        folder = member.row.worktree.path
    try:
        saved = unit_config.read(folder, cleanup=False)
    except unit_config.ConfigRefused as error:
        raise Refusal(str(error)) from error
    if isinstance(saved, unit_config.ConfigMissing):
        return Standby()
    match saved.plan:
        case unit_config.PlanFile(path):
            return PlanGiven(relative_plan(production, str(path)))
        case unit_config.StandbyPlan():
            return Standby()
        case unit_config.PermanentPlan():
            return Standby(permanent=True)


def launch_request(args: argparse.Namespace, *,
                   record: staff.StaffSnapshot | None = None, allow_namesakes: bool = False,
                   profile_snapshot: models_registry.RegistryEditBase | None = None) -> RequestedUnitLaunch:
    record = staff.initial_snapshot() if record is None else record
    production = read_production(cast(str, args.production), record=record)
    try:
        name = unit_names.name(cast(str, args.name))
    except unit_names.BadName as error:
        raise Refusal(str(error)) from error
    if name in ("main", "ci"):
        raise Refusal(f"unit name {name!r} is reserved")
    resumed = cast(str | None, args.resume)
    attached = cast(str | None, getattr(args, "attach", None))
    unit_kind = _unit_admission_kind(production, name, record, resumed or attached or "")
    if not development_roles.is_test_kind(unit_kind):
        allow_namesakes = False
    elif profile_snapshot is not None:
        allow_namesakes = (bool(cast(str, args.profile))
                           or has_unit_launch_profile(production, name, record, profile_snapshot)
                           or unit_intent_path(production, name).exists())
    remit = cast(str | Path | None, args.remit)
    plan: PlanGiven | BriefGiven | Standby
    if isinstance(remit, Path):
        plan = PlanGiven(relative_plan(production, str(remit)))
    elif remit is not None and remit.strip():
        plan = (PlanGiven(relative_plan(production, remit)) if is_plan_path(remit)
                else BriefGiven(remit, stub_plan(production, name)))
    else:
        plan = recorded_plan(production, name, record, resumed or attached, allow_namesakes=allow_namesakes)
    identity = attached if attached is not None else resumed
    session_flag = "--attach" if attached is not None else "--resume"
    cwd = cast(str | None, args.cwd)
    if (identity is None) != (cwd is None):
        raise Refusal(f"{session_flag} and --cwd must be given together")
    if identity is not None and isinstance(plan, BriefGiven):
        raise Refusal(f"{session_flag} cannot take a brief; give a plan path or no remit")
    session: NewSession | ResumedSession = (
        ResumedSession(identity, Path(cwd).expanduser().resolve(),
                       AttachRunningSession() if attached is not None else ResumeStoppedSession())
        if identity is not None and cwd is not None else NewSession()
    )
    port = cast(int | None, args.port)
    timeout = cast(float, args.timeout)
    if port is not None and not 1 <= port <= 65535:
        raise Refusal("--port must be between 1 and 65535")
    if timeout < 0:
        raise Refusal("--timeout must be nonnegative")
    requested_type = cast(staff.UnitType | None, getattr(args, "unit_type", None))
    pending = opening_record(production, name, unit_kind=unit_kind)
    # An opening from a retired pilot cannot set the new unit type.
    if pending.exists() and not (allow_namesakes and _retired_pilot_opening(production, name, record) == pending):
        fields = cast(dict[str, str], json.loads(pending.read_text(encoding="utf-8")))
        saved_type = saved_unit_type(fields)
        if requested_type is not None and requested_type != saved_type:
            raise Refusal(f"unit {name}: explicit unit_type conflicts with pending admission")
        requested_type = saved_type
    member = checked_unit_member(production, name, record,
        identity=session_staff.LiveSession(identity) if identity is not None else session_staff.NO_SESSION,
        allow_namesakes=allow_namesakes)
    worktree = default_worktree(production, name)
    branch = worktrees.main_unit_branch(name)
    if isinstance(member, staff_sources.MemberFound) and isinstance(member.row.worktree, staff.PresentWorktree):
        recorded = unit_lookup.local_worktree(member).path
        if isinstance(session, NewSession) or recorded != worktree or os.path.lexists(recorded):
            saved_make = worktree_records.checkout_record(recorded)
            if saved_make is not None and worktrees.pending_checkout(recorded, production.checkout, saved_make.branch):
                branch = saved_make.branch
            else:
                observed = git(replace(production, checkout=recorded), "branch", "--show-current", check=False)
                branch = observed.stdout.strip()
                if observed.returncode or not branch:
                    raise Refusal(f"{recorded}: cannot read the recorded worktree branch")
            require_unit_worktree(production, recorded, branch)
            worktree = recorded
    else:
        legacy_branch = worktrees.extra_unit_branch(name, worktree.name)
        if (worktrees.pending_checkout(worktree, production.checkout, legacy_branch)
                or (os.path.lexists(worktree)
                    and worktree_records.registered_checkout(worktree, production.checkout, legacy_branch))):
            branch = legacy_branch
    unit_type = requested_type or "direct"
    if isinstance(member, staff_sources.MemberFound):
        if not isinstance(member.row.unit_type, staff.UnitDetails):
            raise Refusal(f"unit {name}: staff has no unit details")
        if requested_type is not None and requested_type != member.row.unit_type.value:
            raise Refusal(f"unit {name}: explicit unit_type conflicts with staff")
        unit_type = member.row.unit_type.value
    return RequestedUnitLaunch(
        production=production,
        allow_namesakes=allow_namesakes,
        unit_kind=unit_kind,
        requested_name=name,
        unit=name,
        branch=branch,
        worktree=worktree,
        plan=plan,
        port=SuppliedCell(str(port)) if port is not None else OmittedCell(),
        session=session,
        timeout=timeout,
        responsibilities=tuple(cast(list[str], getattr(args, "responsibility", None) or [])),
        unit_type=unit_type,
        code_mode=staff.CodeMode() if getattr(args, "code_mode", False) else staff.NoCodeMode(),
    )


def plan_text(config: unit_config.UnitConfig) -> str:
    plan = config.plan
    if isinstance(plan, unit_config.PlanFile):
        return plan.path.as_posix()
    return "standby" if isinstance(plan, unit_config.StandbyPlan) else "permanent"


def row_is_present(request: RequestedUnitLaunch, member: staff_sources.MemberFound | staff_sources.NoSuchMember,
                   record: staff.StaffSnapshot, *, pending: bool) -> NoUnitRow | ExistingUnitRow:
    """Read the unit configuration in its recorded worktree."""
    holder = record.unit_by_worktree(remote.local_machine(), request.worktree)
    if holder is not None and (isinstance(member, staff_sources.NoSuchMember) or holder.id != member.row.id):
        raise Refusal(f"worktree {request.worktree} for {request.unit} is already used by {holder.name}")
    worktree = (unit_lookup.local_worktree(member).path if isinstance(member, staff_sources.MemberFound)
                else request.worktree)
    config = unit_config.read(worktree, cleanup=False)
    if isinstance(config, unit_config.ConfigMissing):
        if (not pending and isinstance(request.session, NewSession) and isinstance(member, staff_sources.MemberFound)
                and isinstance(member.row.worktree, staff.PresentWorktree)):
            raise Refusal(config.reason)
        return NoUnitRow()
    branch = subprocess.run(["git", "-C", str(worktree), "branch", "--show-current"],
                            text=True, capture_output=True, check=False).stdout.strip()
    existing = ExistingUnitRow(plan_text(config), worktree, branch)
    if not isinstance(request.session, ResumedSession):
        for cell, actual, expected in (("Worktree", str(worktree), str(request.worktree)),
                                       ("Branch", branch, request.branch)):
            if actual != expected:
                raise Refusal(f"unit {request.unit} {cell} is {actual!r}; expected {expected!r}")
    return existing


def recorded_mode(request: UnitLaunch, plan: str) -> str:
    subject_prefix = f"production({request.production.name}): add unit {request.identity.unit} ("
    subjects = git(request.production, "log", "--format=%s", "--fixed-strings",
                   f"--grep={subject_prefix}", request.production.merge_branch).stdout.splitlines()
    for subject in subjects:
        if subject in (subject_prefix + "plan)", subject_prefix + "brief)", subject_prefix + "standby)",
                       subject_prefix + "permanent)"):
            return subject.removeprefix(subject_prefix).removesuffix(")")
    if plan in ("standby", "permanent"):
        return plan
    stub = stub_plan(request.production, request.identity.unit)
    if plan == stub.as_posix():
        path = request.production.checkout / stub
        # A missing stub is a brief whose stub write stopped after its config was published.
        if not path.exists() or "## Source\n\n" in path.read_text(encoding="utf-8"):
            return "brief"
    return "plan"


def worktree_on_branch(request: UnitLaunch) -> bool:
    worktree = request.worktree
    require_unit_worktree(request.production, worktree, request.branch)
    if not worktree.exists() and not worktree.is_symlink():
        return False
    top = subprocess.run(["git", "-C", str(worktree), "rev-parse", "--show-toplevel"],
                         text=True, capture_output=True, check=False)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != worktree.resolve():
        raise Refusal(f"worktree path {worktree} is already in use")
    checkout_git = git(request.production, "rev-parse", "--git-common-dir").stdout.strip()
    worktree_git = subprocess.run(["git", "-C", str(worktree), "rev-parse", "--git-common-dir"],
                                  text=True, capture_output=True, check=False)
    checkout_common = (request.production.checkout / checkout_git).resolve()
    worktree_common = (worktree / worktree_git.stdout.strip()).resolve()
    if worktree_git.returncode != 0 or worktree_common != checkout_common:
        raise Refusal(f"worktree path {worktree} is already in use")
    branch = subprocess.run(["git", "-C", str(worktree), "branch", "--show-current"],
                            text=True, capture_output=True, check=False)
    if branch.returncode != 0 or branch.stdout.strip() != request.branch:
        raise Refusal(f"worktree {worktree} is not on {request.branch}")
    return True


def _first_error_line(error: Exception) -> str:
    return str(error).partition("\n")[0].removeprefix("ERROR: ")


@contextmanager
def model_errors(role: Literal["units", "showrunners"]) -> Generator[None]:
    """Name the command that sets the role model when the role has no usable model."""
    try:
        yield
    except models_registry.ProfileChangePending:
        raise
    except ValueError as error:
        raise Refusal(f"ERROR: {_first_error_line(error)}. "
                      + f"Run agents set-model {role} <model> <effort> to set the model.") from error


def _claude_unit_settings(request: UnitLaunchConfiguration,
                          configuration: models_registry.LaunchModelConfiguration) -> models_registry.LaunchSettings:
    """Read the model of a Claude unit. Its role can name Codex."""
    record = staff.initial_snapshot()
    member = _unit_member(request.production, request.unit_id, record,
                          request.session.session_id if isinstance(request.session, ResumedSession) else "")
    if member is not None and development_roles.base_kind(member.kind) == "unit":
        return member_launch.staff_launch_settings(member, record, configuration, resume_family="claude")
    owner = unit_profile_owner(request.production, request.unit_id, record, "program")
    return models_registry.resolve_owned_profile(owner, configuration, requested_family="claude").settings


def director_agent(request: UnitLaunchConfiguration, *,
                   intent: member_launch.UnitLaunchIntent | member_launch.NoUnitLaunchIntent =
                   member_launch.NO_UNIT_LAUNCH_INTENT) -> DirectorAgent:
    """Resolve the unit director in this script's checkout before any writes."""
    if isinstance(intent, member_launch.UnitLaunchIntent):
        return verify_unit_profile(request, intent, check_capacity=True)
    try:
        with chdir(request.production.checkout), model_errors("units"):
            configuration = models_registry.current_launch_snapshot()
            settings = _claude_unit_settings(request, configuration)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Refusal(f"ERROR: {_first_error_line(error)}") from error
    return DirectorAgent(settings.model, Effort(settings.effort), configuration)


class NoUnitProfileEdit(NamedTuple):
    """The launch uses the saved profile."""


class UnitProfilePreparation(NamedTuple):
    owner: models_registry.EnrolledProfileOwner | models_registry.ProspectiveUnitOwner
    profile: models_registry.ResolvedProfile
    edit: models_registry.ConditionalProfileEdit | models_registry.ConditionalUnitRekey | NoUnitProfileEdit


class NewPilotLaunch(NamedTuple):
    """The caller requests a new pilot."""


class PendingPilotPublication(NamedTuple):
    """The pilot has a saved intent and awaits publication proof."""

    preconditions: models_registry.PilotWritePreconditions


class ConfirmedPilotPublication(NamedTuple):
    """The pilot intent has a confirmed publication receipt."""

    preconditions: models_registry.PilotWritePreconditions
    receipt: models_registry.ConfirmedRegistryCommit


class NoPilotLaunch(NamedTuple):
    """The launch uses ordinary profile selection."""


SavedPilotPublication = PendingPilotPublication | ConfirmedPilotPublication
PilotLaunch = NewPilotLaunch | SavedPilotPublication


def read_pilot_approval(path: Path, *, reservation: bool = False) -> SavedPilotPublication | NoPilotLaunch:
    try:
        saved = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoPilotLaunch()
    if not isinstance(saved, dict):
        raise Refusal(f"{path}: invalid pilot publication receipt")
    fields = cast(dict[str, object], saved)
    if reservation and fields.get("pilot_admitted") is True:
        return NoPilotLaunch()
    if not fields.keys() & {"pilot_expected_absent", "pilot_preconditions", "pilot_publication", "profile_commit"}:
        return NoPilotLaunch()
    rows = fields.get("pilot_preconditions")
    triples: list[tuple[str, str, str]] = []
    if fields.get("pilot_expected_absent") is not True or not isinstance(rows, list):
        raise Refusal(f"{path}: invalid pilot publication receipt")
    for row in cast(list[object], rows):
        if not isinstance(row, list):
            raise Refusal(f"{path}: invalid pilot write preconditions")
        values = cast(list[object], row)
        if len(values) != 3 or not all(isinstance(value, str) for value in values):
            raise Refusal(f"{path}: invalid pilot write preconditions")
        section, key, value = cast(list[str], values)
        triples.append((section, key, value))
    preconditions = models_registry.PilotWritePreconditions(tuple(triples))
    commit = fields.get("profile_commit")
    match fields.get("pilot_publication"):
        case "pending" if "profile_commit" not in fields:
            return PendingPilotPublication(preconditions)
        case "confirmed" if isinstance(commit, str):
            return ConfirmedPilotPublication(preconditions, models_registry.ConfirmedRegistryCommit(commit))
        case _:
            raise Refusal(f"{path}: invalid pilot publication receipt")


def pilot_intent_text(intent: member_launch.UnitLaunchIntent, publication: SavedPilotPublication, *,
                      admitted_owner: staff.StaffId | None = None) -> str:
    fields: dict[str, object] = {**intent.to_file(), "pilot_expected_absent": True,
                                "pilot_preconditions": publication.preconditions.rows}
    if isinstance(publication, ConfirmedPilotPublication):
        fields.update(pilot_publication="confirmed", profile_commit=publication.receipt.commit_id)
    else:
        fields["pilot_publication"] = "pending"
    if admitted_owner is not None:
        fields.update(pilot_admitted=True, pilot_admitted_owner=admitted_owner)
    return json.dumps(fields, sort_keys=True) + "\n"


def unit_profile_owner(production: Production, unit: str, record: staff.StaffSnapshot,
                       intent_id: str) -> models_registry.EnrolledProfileOwner | models_registry.ProspectiveUnitOwner:
    parent_id = production.owner.id
    kind = _unit_admission_kind(production, unit, record)
    member = next((row for row in staff.active(record, kind)
                   if row.name == unit and row.parent == staff.ReportsTo(parent_id)), None)
    if member is not None:
        owner = models_registry.resolve_profile_owner("unit", member.id, record)
        if isinstance(owner, models_registry.EnrolledProfileOwner):
            return owner
    return models_registry.prospective_unit_owner(unit, parent_id, intent_id, record)


def _unit_member(production: Production, unit: str, record: staff.StaffSnapshot, native: str) -> staff.StaffRow | None:
    """Find the staff row of a resumed conversation or of an enrolled unit."""
    if native:
        return record.by_current_session(native)
    owner = unit_profile_owner(production, unit, record, "program")
    return record.by_id(staff.StaffId(owner.staff_id)) if isinstance(owner, models_registry.EnrolledProfileOwner) else None


def has_conversation(session_id: str) -> bool:
    """Search the folder of each Claude account. Claude writes startup lines before the first message."""
    return any(_holds_message(path) for path in sessions.transcript_locations(session_id))


def _holds_message(transcript: Path) -> bool:
    with transcript.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                fields = cast(object, json.loads(line))
            except ValueError:
                # Claude can stop while it writes a line.
                continue
            if isinstance(fields, dict) and cast(dict[str, object], fields).get("type") in ("user", "assistant"):
                return True
    return False


def _has_no_conversation(row: staff.StaffRow) -> bool:
    """Tell whether an interrupted Claude start enrolled this live unit and then made no conversation."""
    if (development_roles.is_test_kind(row.kind)
            or models_registry.conversation_family(row) != "claude" or not isinstance(row.worktree, staff.PresentWorktree)
            or row.worktree.machine != remote.local_machine()
            or not isinstance(sessions.session_liveness(row.current_session), sessions.SessionNotLive)):
        return False
    return not has_conversation(row.current_session)


def _replaced_brief_record(request: UnitLaunch) -> Path:
    """Name the file with the brief conversation that the start of the plan replaces. It lets a retry replace it."""
    return _unit_state_folder(request.production, "add-unit-replaced-briefs", request.unit_kind) / f"{request.unit_id}.session"


def _holds_replaced_brief(request: UnitLaunch, row: staff.StaffRow) -> bool:
    """Tell whether this staff row still names the brief conversation that the plan replaced."""
    record = _replaced_brief_record(request)
    return record.exists() and record.read_text(encoding="utf-8").strip() == row.current_session


def _gives_row_to_start(request: UnitLaunch, row: staff.StaffRow) -> bool:
    """Tell whether a new start takes this staff row: its session has no conversation, or its brief became a plan."""
    return _holds_replaced_brief(request, row) or _has_no_conversation(row)


def _running_brief(unit: str) -> Refusal:
    return Refusal(f"{unit} still runs its brief. Run {shlex.join(['agents', 'stop', unit])}, then repeat this start.")


def _require_stopped_brief(row: staff.StaffRow) -> None:
    """Refuse to replace a brief conversation that can still run."""
    if models_registry.conversation_family(row) == "codex":
        observed = herdr.read_conversation(row.current_session, "codex")
        running = isinstance(observed, herdr.LiveConversation) and len(observed.pids) == 1
        if not running:
            require_stopped_codex_unit(row.name, row)
    else:
        running = not isinstance(sessions.session_liveness(row.current_session), sessions.SessionNotLive)
    if running:
        raise _running_brief(row.name)


def require_no_stopped_conversation(row: staff.StaffRow) -> None:
    """Refuse a new session for a stopped unit. Its staff row keeps the earlier conversation."""
    if models_registry.conversation_family(row) == "codex":
        stopped = isinstance(herdr.read_conversation(row.current_session, "codex"), herdr.StoppedConversation)
    else:
        stopped = (isinstance(sessions.session_liveness(row.current_session), sessions.SessionNotLive)
                   and has_conversation(row.current_session))
    if stopped:
        raise Refusal(f"{row.name} is stopped and keeps its conversation. Run {shlex.join(['agents', 'resume', row.name])}.")


def replace_start_session(row: staff.StaffRow, native: staff.StaffId, family: member_launch.Family, home: Path) -> staff.StaffRow:
    """Give the staff row of a start without a conversation the session of the new start."""
    if not isinstance(row.ownership, staff.RecordedOwnership):
        return staff.update_current_session(row.current_session, native, home=staff.SessionHome(home))
    start = staff.NativeOwnerStart(family, remote.local_machine(), datetime.now(UTC))
    return staff.update_current_session(row.current_session, native, home=staff.SessionHome(home),
                                        expected_owner=row, owner_start=start)


class KeptClaudeStart(NamedTuple):
    """The saved Claude start of a live unit that has a conversation or a process."""

    session_id: str
    home: Path
    settings: models_registry.LaunchSettings | None
    runs: bool

    def launch(self, label: str) -> member_launch.ConfiguredLaunch | None:
        """Return the saved settings. An older opening has none."""
        from scripts.accounts import accounts

        return None if self.settings is None else member_launch.ConfiguredLaunch(
            accounts.numbered_account_label(label, "claude"), member_launch.ModelId(self.settings.model),
            member_launch.Effort(self.settings.effort), self.home, self.settings.service_tier)


def kept_claude_start(pending: Path) -> KeptClaudeStart | None:
    """Read a saved Claude start. Return None when it has no conversation and no process."""
    observed = _observe_opening(pending)
    if isinstance(observed, NoOpeningRecord):
        return None
    fields = read_opening(pending)
    session_id = str(staff.native_id(fields["session_id"]))
    home = Path(fields["config_dir"]) if fields.get("config_dir") else _opening_home(fields)
    runs = isinstance(observed, LivePendingOpening)
    if not runs and not has_conversation(session_id):
        return None
    settings = (models_registry.LaunchSettings("claude", fields["model"], fields.get("effort", ""), fields.get("service_tier", ""))
                if fields.get("model") else None)
    return KeptClaudeStart(session_id, home, settings, runs)


def saved_claude_account(home: Path, *, starts: bool, resume: bool) -> ClaudeLaunchAccount:
    """Read the account of a saved Claude start from its home."""
    from scripts.accounts import accounts
    from scripts.whoami import agent_accounts

    identity = accounts.account_identity(agent_accounts.ClaudeConfigHome(home, agent_accounts.ClaudeConfigLayout.EXPLICIT))
    if not isinstance(identity, agent_accounts.NumberedAccount):
        raise Refusal(f"{home}: the saved start has no numbered Claude account")
    if starts:
        _ = accounts.prepare_claude_launch(identity.label, resume=resume)
    return accounts.NamedAccount(identity.label, home)


def live_codex_start(production: Production, unit: str, record: staff.StaffSnapshot, native: str) -> bool:
    """Tell whether this start of a live unit uses Codex. The role selects the program only for a new unit."""
    member = _unit_member(production, unit, record, native)
    if member is not None and models_registry.conversation_family(member) == "codex":
        return True
    pending = opening_record(production, unit, unit_kind=_unit_admission_kind(production, unit, record, native))
    opening = read_opening(pending)
    codex_opening = "terminal" in opening or "launch_marker" in opening
    if native:
        return codex_opening and native in (opening.get("session_id"), opening.get("resume"))
    intent = member_launch.read_unit_launch_intent(unit_intent_path(production, unit))
    codex_intent = isinstance(intent, member_launch.UnitLaunchIntent) and intent.account.tool == "codex"
    claude_opening = bool(opening.get("session_id")) and not codex_opening and "resume" not in opening
    if codex_intent and claude_opening and isinstance(intent, member_launch.UnitLaunchIntent) and not intent.cast_worktree:
        # The Claude start is newer than this intent of an earlier Codex start.
        _clear_unit_intent(production, unit)
        codex_intent = False
    if codex_opening or codex_intent:
        # Continue a start that has a conversation or a process. Drop each other start.
        if (opening.get("session_id") or opening.get("resume")
                or isinstance(intent, member_launch.UnitLaunchIntent) and intent.cast_worktree):
            return True
        # Without a process mark, no record can prove that the start stopped.
        if codex_opening and not (opening.get("launch_marker") or opening.get("first_turn_pid")):
            return True
        pane = codex_start_pane(opening)
        if pane.runs:
            return True
        codex_role = (member is None or _has_no_conversation(member)) and _role_selects_codex(production, unit, record)
        _clear_unit_intent(production, unit)
        close_codex_start_pane(unit, pane)
        pending.unlink(missing_ok=True)
        print(dropped_start(unit))
        return codex_role
    if opening.get("session_id") and kept_claude_start(pending) is None:
        pending.unlink()
        print(dropped_start(unit))
        opening = {}
    if opening or member is not None and not _has_no_conversation(member):
        return False
    return _role_selects_codex(production, unit, record)


def dropped_start(name: str) -> str:
    return (f"{name}: dropped the saved start. It has no saved conversation and no process. "
            + "This start uses the current role and account.")


def _role_selects_codex(production: Production, unit: str, record: staff.StaffSnapshot) -> bool:
    owner = unit_profile_owner(production, unit, record, "program")
    try:
        with model_errors("units"):
            return models_registry.resolve_owned_profile(owner, models_registry.current_launch_snapshot()).settings.kind == "codex"
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Refusal(f"ERROR: {_first_error_line(error)}") from error


class CodexStartPane(NamedTuple):
    """The present pane of a saved Codex start. No place means that the pane is gone.

    `owned` means that the pane has the saved terminal. A pane ID alone can name a pane of another session.
    """

    place: herdr.HerdrPlace | None
    runs: bool
    owned: bool


def close_codex_start_pane(name: str, pane: CodexStartPane) -> None:
    """Close the pane of a dropped start only when the saved terminal proves it."""
    if pane.place is None:
        return
    if pane.owned:
        herdr.close_agent(pane.place.session, pane.place.pane)
    else:
        print(f"{name}: pane {pane.place.pane} stays open. The saved start has no terminal ID for it.")


def codex_start_pane(fields: Mapping[str, str]) -> CodexStartPane:
    """Find the claimed terminal. Refuse a process of this start that runs outside it."""
    place, owned = None, False
    if fields.get("herdr_session") and fields.get("pane"):
        client, terminal = herdr.Herdr(fields["herdr_session"]), fields.get("terminal", "")
        row = next((row for row in client.panes()
                    if (row.get("terminal_id") == terminal if terminal else row["pane_id"] == fields["pane"])), None)
        if row is not None:
            place, owned = herdr.HerdrPlace(client.session, row["pane_id"]), bool(terminal)
            if not isinstance(client.pane_activity(place.pane), herdr.PaneAtShell):
                return CodexStartPane(place, runs=True, owned=owned)
    require_no_codex_start_process(fields.get("launch_marker", ""), saved_first_turn(fields))
    return CodexStartPane(place, runs=False, owned=owned)


def require_no_codex_start_process(marker: str, saved: herdr.AgentProcessIdentity | None) -> None:
    """Refuse while a process of the saved start runs outside the claimed terminal."""
    if marker and (processes := herdr.codex_processes_for_launch(marker)):
        raise Refusal(" ".join(stop_first_turn(process, "the Codex start still runs outside the claimed terminal")
                               for process in processes))
    if saved is None or (current := herdr.agent_process_identity(saved.pid)) is None:
        return
    if isinstance(current.start_ticks, herdr.ProcessGenerationUnavailable):
        raise Refusal(current.start_ticks.reason)
    if current == saved:
        if marker:
            raise Refusal(f"pid {saved.pid}: the saved launch marker is unproved. "
                          + f"Run ps -p {saved.pid} -o pid,lstart,args to inspect the process.")
        raise Refusal(stop_first_turn(saved, "the Codex process still runs outside the claimed terminal"))


def enrolled_unit_profile(owner: models_registry.EnrolledProfileOwner, record: staff.StaffSnapshot,
                          snapshot: models_registry.RegistryEditBase, family: models_registry.ProfileFamily,
                          ) -> models_registry.ResolvedProfile:
    """Keep the settings of the saved launch when the role has no model for the program."""
    return member_launch.profile_or_saved_launch(
        lambda: models_registry.resolve_owned_profile(owner, snapshot, requested_family=family),
        record.by_id(staff.StaffId(owner.staff_id)), family, owner.key, snapshot.revision)


def prepare_unit_profile(request: UnitLaunchConfiguration, record: staff.StaffSnapshot,
                         snapshot: models_registry.RegistryEditBase | None, intent_id: str,
                         candidate: str, prior: member_launch.UnitLaunchIntent | member_launch.NoUnitLaunchIntent,
                         pilot: PilotLaunch | NoPilotLaunch, *,
                         family: models_registry.ProfileFamily = "assigned") -> UnitProfilePreparation:
    owner = unit_profile_owner(request.production, request.unit_id, record, intent_id)
    if not isinstance(pilot, NoPilotLaunch):
        if (not isinstance(request.session, NewSession)
                or not (development_roles.is_test_kind(_unit_admission_kind(request.production, request.unit_id, record))
                        and development_roles.is_test_kind(request.production.owner.kind))):
            raise Refusal("--profile requires a new test unit and test parent")
        if isinstance(pilot, (PendingPilotPublication, ConfirmedPilotPublication)):
            if not isinstance(prior, member_launch.UnitLaunchIntent):
                raise Refusal(f"{request.unit_id}: the pilot publication has no saved launch intent")
            if candidate and models_registry.parse_role_profile(candidate) != prior.profile.triple:
                raise Refusal(f"{request.unit_id}: --profile differs from the saved launch intent")
            return UnitProfilePreparation(owner, prior.profile, NoUnitProfileEdit())
        if not isinstance(owner, models_registry.ProspectiveUnitOwner):
            raise Refusal(f"{request.unit_id}: --profile requires a new unit")
        assert snapshot is not None
        triple = models_registry.parse_role_profile(candidate)
        change = models_registry.prepare_pilot_profile_edit(owner, snapshot, triple)
        return UnitProfilePreparation(owner, change.result, change)
    assert snapshot is not None
    with model_errors("units"):
        if isinstance(owner, models_registry.ProspectiveUnitOwner):
            rekey = models_registry.prepare_unit_rekey(owner, snapshot, requested_family=family)
            return UnitProfilePreparation(owner, rekey.result, rekey)
        profile = enrolled_unit_profile(owner, record, snapshot, family)
    return UnitProfilePreparation(owner, profile, NoUnitProfileEdit())


def _located_pilot_intent(parent: staff.StaffId, unit: str) -> Path | None:
    locator = pilot_intent_locator(parent, unit)
    try:
        location = Path(locator.read_text(encoding="utf-8").removesuffix("\n"))
    except FileNotFoundError:
        return None
    if (not location.is_absolute() or location.name != locator.name or location.parent.name != parent
            or location.parent.parent.name != "add-unit-intents"):
        raise ValueError(f"{locator}: invalid pilot intent location")
    try:
        _ = location.stat()
    except FileNotFoundError:
        return None
    return location


def unit_intent_path(production: Production, unit: str) -> Path:
    if development_roles.is_test_kind(production.owner.kind):
        if (located := _located_pilot_intent(production.owner.id, unit)) is not None:
            return located
    return unit_git_dir(production) / "add-unit-intents" / production.owner.id / f"{unit}.json"


def launch_intent_path(request: UnitLaunchConfiguration) -> Path:
    return unit_intent_path(request.production, request.unit_id)


def _clear_unit_intent(production: Production, unit: str) -> None:
    unit_intent_path(production, unit).unlink(missing_ok=True)
    if development_roles.is_test_kind(production.owner.kind):
        pilot_intent_locator(production.owner.id, unit).unlink(missing_ok=True)


def _interrupted_pilot_retired(fields: dict[str, object], record: staff.StaffSnapshot,
                               parent: staff.StaffRow, unit: str) -> bool:
    """Require a new retirement of this parent's unit after the enrollment attempt."""
    key = fields.get("pilot_retirement_key")
    owner = fields.get("pilot_pending_owner")
    return (record.completeness is staff.StaffCompleteness.COMPLETE
            and fields.get("parent_id") == parent.id and fields.get("name") == unit
            and isinstance(key, str) and key in record.retired_test_model_keys
            and any(key == registry_rows.RoleKey("unit", (name, unit), "model").encoded()
                    for name in parent.current_and_former_names)
            and isinstance(owner, str) and bool(owner) and record.by_member_reference(owner) is None
            and not any(row.parent == staff.ReportsTo(parent.id) and unit in row.current_and_former_names
                        for row in record.all_rows))


def _legacy_codex_receipt(path: Path, owner: str, opening: dict[str, str], native: str) -> bool:
    """Match the old opening to the original owner's exact Codex turn."""
    from scripts.agents.stop_resume import CodexProducerPromptCursor

    if (any(key.startswith("handoff_") for key in opening)
            or opening.get("session_id") != native or opening.get("resume") != native
            or not opening.get("prompt") or not opening.get("prompt_confirmed_at")):
        return False
    try:
        intent = member_launch.read_unit_launch_intent(path)
        if not isinstance(intent, member_launch.UnitLaunchIntent) or intent.account.tool != "codex":
            return False
        start = datetime.fromisoformat(opening.get("launched_at", ""))
        if start.tzinfo is None:
            return False
        transcript = herdr.SessionTranscript(intent.home, staff.native_id(owner))
        receipt = CodexProducerPromptCursor(transcript, start).submitted_prompt(opening["prompt"], exact=True)
        return isinstance(receipt, herdr.PromptSubmitted) and receipt.at.isoformat() == opening["prompt_confirmed_at"]
    except (ValueError, staff.StaffRefused, OSError):
        return False


def _retired_pilot_opening(production: Production, unit: str, record: staff.StaffSnapshot, *,
                           legacy_identity: str | None = None) -> Path | None:
    """Find the opening for an admitted pilot that the authority removed."""
    if (record.completeness is not staff.StaffCompleteness.COMPLETE
            or not development_roles.is_test_kind(production.owner.kind)
            or not development_roles.is_test_kind(_unit_admission_kind(production, unit, record))):
        return None
    path = unit_intent_path(production, unit)
    if not isinstance(read_pilot_approval(path), ConfirmedPilotPublication):
        return None
    try:
        fields = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    owner = fields.get("pilot_admitted_owner")
    if fields.get("pilot_admitted") is not True:
        if not _interrupted_pilot_retired(fields, record, production.owner, unit):
            return None
        owner = fields["pilot_pending_owner"]
    opening = path.parents[2] / "add-unit-openings" / production.owner.id / path.name
    pending = read_opening(opening)
    native = pending.get("session_id") or pending.get("resume")
    if legacy_identity is not None:
        if not legacy_identity or fields.get("parent_id") != production.owner.id or fields.get("name") != unit:
            return None
        if owner != legacy_identity:
            legacy = read_opening(opening.parent.parent / opening.name)
            if not isinstance(owner, str) or not owner or not fields.get("intent_id"):
                return None
            linked = (legacy.get("handoff_owner") == owner and legacy.get("handoff_session") == legacy_identity
                      and legacy.get("handoff_intent") == fields["intent_id"])
            if not linked and not _legacy_codex_receipt(path, owner, legacy, legacy_identity):
                return None
    if any((owner == row.id or native == row.current_session
            or (owner is None and unit in row.current_and_former_names
                and row.parent == staff.ReportsTo(production.owner.id)))
           for row in record.all_rows):
        return None
    return opening


def _clear_retired_pilot_intent(production: Production, unit: str, record: staff.StaffSnapshot) -> None:
    """Release the retired pilot's intent and opening under the slot lock."""
    if (opening := _retired_pilot_opening(production, unit, record)) is not None:
        opening.unlink(missing_ok=True)
        _clear_unit_intent(production, unit)


def _pilot_intent_parents(record: staff.StaffSnapshot, address: registry_rows.RoleKey) -> tuple[staff.StaffRow, ...]:
    if address.role != "unit" or address.setting != "model" or len(address.components) not in (1, 2):
        raise ValueError("expected a named unit profile")
    name = address.components[-1]
    if not name or Path(name).name != name or name in (".", ".."):
        raise ValueError("invalid pilot unit name")
    scope = address.components[0] if len(address.components) == 2 else ""
    return tuple(row for row in record.rows if row.kind == "test_showrunner"
                 and isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc))
                 and (not scope or scope in row.current_and_former_names
                      or scope == models_registry.TEST_UNIT_PROFILE_SCOPE + row.id))


def pilot_intent_active_here(record: staff.StaffSnapshot, address: registry_rows.RoleKey, value: str) -> bool:
    """Check the saved intent on this host. An empty value checks any profile at the address."""
    parents = _pilot_intent_parents(record, address)
    name = address.components[-1]
    for parent in parents:
        try:
            path = _located_pilot_intent(parent.id, name)
            if path is None:
                doc = parent.doc
                if not isinstance(doc, (staff.LiveDoc, staff.WrappedDoc)) or not staff.same_worktree_host(
                        doc.machine, remote.local_machine()):
                    continue
                try:
                    _ = doc.path.stat()
                except FileNotFoundError:
                    continue
                path = unit_intent_path(read_production(parent, record=record), name)
            if isinstance(read_pilot_approval(path, reservation=True), NoPilotLaunch):
                continue
            intent = member_launch.read_unit_launch_intent(path)
            # Pruning can remove the retirement key. Keep the proof for the next Add Unit.
            fields = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            if _interrupted_pilot_retired(fields, record, parent, name):
                try:
                    with staff.slot_operation(sha256(name.encode()).hexdigest(), name):
                        if json.loads(path.read_text(encoding="utf-8")) != fields:
                            return True
                        fields.update(pilot_admitted=True, pilot_admitted_owner=fields["pilot_pending_owner"])
                        write_text_atomic(path, json.dumps(fields, sort_keys=True) + "\n")
                except staff.StaffSlotBusy:
                    return True
                continue
        except Refusal as error:
            raise ValueError(str(error)) from error
        if (isinstance(intent, member_launch.UnitLaunchIntent)
                and intent.intent_id
                and (intent.parent_id, intent.name, intent.profile.key) == (parent.id, name, address.encoded())
                and (not value or intent.profile.triple.value() == value)):
            return True
    return False


def pilot_profile_reserved(address: registry_rows.RoleKey, value: str, record: staff.StaffSnapshot) -> bool:
    """Keep a matching profile only while the pilot intent exists."""
    if pilot_intent_active_here(record, address, value):
        return True
    parents = _pilot_intent_parents(record, address)
    if not parents:
        return False
    key = address.encoded()
    peer = remote.other_machine()
    for parent in parents:
        doc = parent.doc
        if not isinstance(doc, (staff.LiveDoc, staff.WrappedDoc)) or staff.same_worktree_host(
                doc.machine, remote.local_machine()):
            continue
        if not staff.same_worktree_host(doc.machine, peer):
            print(f"Kept {key} because the pilot intent check has no route to {doc.machine}.", file=sys.stderr)
            return True
    arguments = ["_pilot-intent-active", key]
    if value:
        arguments.append(value)
    status, output = remote.run_remote(arguments)
    if status == 255:
        print(f"Kept {key} because {peer} did not answer the pilot intent check.", file=sys.stderr)
    elif status or output not in ("active", "absent"):
        print(f"Kept {key} because {peer} did not confirm the pilot intent status.", file=sys.stderr)
    return status != 0 or output != "absent"


class PilotAssignment(NamedTuple):
    parent: str
    unit: str
    worker: str
    parent_assignment_id: str


class PilotWorkerResult(NamedTuple):
    worker_dispatch_id: str
    result: str


def _pilot_assignment(parent: str, unit: str, worker: str, parent_assignment_id: str) -> PilotAssignment:
    if not parent_assignment_id.strip():
        raise Refusal("the pilot assignment requires a parent assignment ID")
    return PilotAssignment(parent, unit, worker, parent_assignment_id)


def _save_pilot_evidence(path: Path, fields: Mapping[str, object], conflict: str) -> None:
    if not create_text_atomic(path, json.dumps(dict(fields), sort_keys=True) + "\n"):
        _require_pilot_evidence(path, fields, conflict)


def _require_pilot_evidence(path: Path, fields: Mapping[str, object], conflict: str) -> None:
    try:
        saved = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise Refusal(f"the pilot receipt is missing at {path}") from None
    if saved != fields:
        raise Refusal(conflict)


class PilotAssignmentStaff(NamedTuple):
    unit: staff.StaffRow
    worker_id: staff.StaffId
    checkout: Path


def _pilot_assignment_staff(assignment: PilotAssignment, *, parent_call: bool) -> PilotAssignmentStaff:
    record = staff.local_snapshot()
    parents = [row for row in staff.active(record, "test_showrunner") if row.name == assignment.parent]
    if len(parents) != 1:
        raise Refusal("the pilot assignment requires one test parent")
    parent = parents[0]
    units = [row for row in record.find(kind="test_unit", parent=parent.id) if row.name == assignment.unit]
    if len(units) != 1 or not isinstance(units[0].worktree, staff.PresentWorktree):
        raise Refusal("the pilot assignment requires one test unit with a checkout")
    unit = units[0]
    workers = [row for row in record.find(kind="test_worker", parent=unit.id) if row.name == assignment.worker]
    if len(workers) != 1:
        raise Refusal("the pilot assignment requires one test worker under the test unit")
    caller = parent if parent_call else unit
    if staff.runtime_id() != caller.current_session:
        raise Refusal(f"run this pilot assignment operation from {caller.name}")
    assert isinstance(unit.worktree, staff.PresentWorktree)
    return PilotAssignmentStaff(unit, workers[0].id, unit.worktree.path.resolve())


def _pilot_result_fields(text: str, assignment: PilotAssignment) -> dict[str, object]:
    result = cast(object, json.loads(text))
    if not isinstance(result, dict):
        raise Refusal("the pilot result must be a JSON object")
    fields = cast(dict[str, object], result)
    if fields.get("parent_assignment_id") != assignment.parent_assignment_id:
        raise Refusal("the result does not match the saved pilot assignment")
    return fields


def _pilot_worker_result(run: Path, source: Path, members: PilotAssignmentStaff,
                         assignment: PilotAssignment) -> PilotWorkerResult:
    """Read the dispatch ID and result from the ordinary worker completion."""
    from scripts.direct import pass_record
    from scripts.lib import unit_runs
    from scripts.production import worker_admission

    open_run = members.unit.run
    if not (run.is_relative_to(members.checkout)
            or isinstance(open_run, staff.OpenRun) and run == open_run.path.resolve()):
        raise Refusal("--run must identify the test unit run")
    state = unit_runs.read_run_fields(run, strict=True)
    if state.get(unit_runs.OWNER_FIELD) != members.unit.id or not source.is_relative_to(unit_runs.work_root(run)):
        raise Refusal("the worker reply must be inside the test unit run")
    matches: list[tuple[str, str]] = []
    for passed in pass_record.pass_slots(state).values():
        if passed.get("worker_id") != members.worker_id or passed.get("dispatch_kind") != "assign":
            continue
        completion = pass_record.hook_completion(passed)
        if (not isinstance(completion, pass_record.HookCompletion)
                or completion.outcome not in ("done", "late DONE")
                or not completion.reply_file or Path(completion.reply_file).resolve() != source):
            continue
        instance = pass_record.string(passed.get("instance_id"))
        delivery = pass_record.dispatch_delivery(passed)
        if instance and delivery.completion_id:
            matches.append((instance, delivery.completion_id))
    if len(matches) != 1:
        raise Refusal("the ordinary dispatch has no unique accepted worker reply")
    (instance, completion_id), = matches
    text = source.read_text(encoding="utf-8")
    if not worker_admission.reply_ends_dispatch(text, completion_id):
        raise Refusal("the worker reply does not match the ordinary dispatch ID")
    fields = _pilot_result_fields(text.rstrip().rpartition("\n")[0], assignment)
    result = fields.get("result")
    if not isinstance(result, str):
        raise Refusal("the pilot result must contain result text")
    return PilotWorkerResult(instance, result)


def _pilot_assignment_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="add_unit.py --pilot-assignment", allow_abbrev=False)
    _ = parser.add_argument("operation", choices=("reserve", "worker-result", "acknowledge"))
    for option in ("parent", "unit", "worker", "parent-assignment-id"):
        _ = parser.add_argument("--" + option, required=True)
    _ = parser.add_argument("--receipt", type=Path, required=True)
    _ = parser.add_argument("--run", type=Path)
    _ = parser.add_argument("--result-file", type=Path)
    args = parser.parse_args(argv)
    operation = cast(str, args.operation)
    receipt = cast(Path, args.receipt).resolve()
    source = cast(Path | None, args.result_file)
    try:
        assignment = _pilot_assignment(cast(str, args.parent), cast(str, args.unit), cast(str, args.worker),
                                       cast(str, args.parent_assignment_id))
        members = _pilot_assignment_staff(assignment, parent_call=operation == "acknowledge")
        worker_result = receipt.with_suffix(".worker-result.json")
        parent_ack = receipt.with_suffix(".parent-ack.json")
        if not all(path.resolve().is_relative_to(members.checkout) for path in (receipt, worker_result, parent_ack)):
            raise Refusal("the pilot receipts must be inside the test unit checkout")
        reserved = assignment._asdict()
        if operation == "reserve":
            receipt.parent.mkdir(parents=True, exist_ok=True)
            _save_pilot_evidence(receipt, reserved, "the request does not match the saved pilot assignment")
            return 0
        _require_pilot_evidence(receipt, reserved, "the result does not match the saved pilot assignment")
        if source is None:
            raise Refusal("--result-file is required")
        source = source.resolve()
        if operation == "worker-result":
            run = cast(Path | None, args.run)
            if run is None:
                raise Refusal("--run is required for worker-result")
            result = _pilot_worker_result(run.resolve(), source, members, assignment)
            accepted = {**reserved, **result._asdict()}
            _save_pilot_evidence(worker_result, accepted, "the result differs from the accepted worker result")
        else:
            if not source.is_relative_to(members.checkout):
                raise Refusal("--result-file must identify a file inside the test unit checkout")
            fields = _pilot_result_fields(source.read_text(encoding="utf-8"), assignment)
            accepted = {**reserved, "worker_dispatch_id": fields.get("worker_dispatch_id"), "result": fields.get("result")}
            _require_pilot_evidence(worker_result, accepted, "the result does not match the accepted worker dispatch")
            _save_pilot_evidence(parent_ack, accepted, "the result differs from the saved parent acknowledgment")
        print(json.dumps(accepted, sort_keys=True))
        return 0
    except (Refusal, OSError, ValueError) as error:
        print(f"add_unit: {error}", file=sys.stderr)
        return 2


def has_unit_launch_profile(production: Production, unit: str, record: staff.StaffSnapshot,
                            snapshot: models_registry.RegistryEditBase) -> bool:
    if not development_roles.is_test_kind(_unit_admission_kind(production, unit, record)):
        return False
    name = registry_rows.encode_component(unit)
    parent = registry_rows.encode_component(production.name)
    bare = f"unit.{name}.model"
    role_keys = {row.key for row in snapshot.rows if row.section == "roles"}
    if f"unit.{parent}/{name}.model" in role_keys:
        return True
    namesakes = [row for row in staff.active(record, "test_unit") if row.name == unit]
    own = next((row for row in namesakes if row.parent == staff.ReportsTo(production.owner.id)), None)
    if own is not None and (len(namesakes) > 1 or staff.test_unit_profile_key(own.id) in role_keys):
        return True
    if namesakes and own is None:
        # A fresh namesake inherits while the existing unit keeps its override.
        return (any(key in role_keys for key in registry_rows.parse_role_key(bare).settings())
                or any(f"unit.{registry_rows.encode_component(owner.name)}/{name}.model" in role_keys
                       for row in namesakes if (owner := record.parent_of(row)) is not None))
    return len(namesakes) <= 1 and bare in role_keys


def unit_profile_snapshot() -> models_registry.ReadOnlyProfileSnapshot:
    environment = {key: value for key, value in os.environ.items() if key not in models_registry.OPERATION_ENVIRONMENT}
    return models_registry.preview_snapshot(environment)


def verify_unit_profile(request: UnitLaunchConfiguration, intent: member_launch.UnitLaunchIntent, *,
                        check_capacity: bool) -> DirectorAgent:
    """Check the account and profile. Check capacity only before launch."""
    from scripts.accounts import accounts

    pilot = read_pilot_approval(launch_intent_path(request))
    if isinstance(pilot, NoPilotLaunch):
        _ = accounts.validate_unit_launch_account(intent)
    record = staff.authority_snapshot()
    test_unit = development_roles.is_test_kind(_unit_admission_kind(request.production, request.unit_id, record))
    if not test_unit:
        # A live start keeps its saved settings when the role or the enrollment changes.
        settings = intent.profile.settings
        return DirectorAgent(settings.model, Effort(settings.effort),
                             models_registry.LaunchModelConfiguration(*unit_profile_snapshot()))
    if not isinstance(pilot, NoPilotLaunch) and record.completeness is staff.StaffCompleteness.INCOMPLETE:
        raise Refusal(f"{request.unit_id}: the staff authority is unverified")
    owner = unit_profile_owner(request.production, request.unit_id, record, intent.intent_id)
    if owner.enrollment_revision != intent.enrollment_revision:
        if not (isinstance(owner, models_registry.EnrolledProfileOwner)
                and (row := record.by_id(staff.StaffId(owner.staff_id))) is not None
                and pending_owner_opening(request, row, intent.account.tool)):
            raise Refusal(f"{request.unit_id}: enrollment changed after the launch intent")
    snapshot = unit_profile_snapshot()
    if not isinstance(pilot, NoPilotLaunch):
        if (intent.parent_id != request.production.owner.id or intent.name != request.unit_id
                or not (development_roles.is_test_kind(_unit_admission_kind(request.production, intent.name, record))
                        and development_roles.is_test_kind(request.production.owner.kind))):
            raise Refusal(f"{request.unit_id}: the pilot name or parent changed")
        if (not isinstance(pilot, ConfirmedPilotPublication)
                or installed_pilot_commit(snapshot.path, intent) != pilot.receipt):
            raise Refusal(f"{request.unit_id}: profile publication is pending on this host")
    profile = models_registry.resolve_owned_profile(owner, snapshot)
    if (profile.key, profile.triple, profile.settings, profile.expanded_model) != (
            intent.profile.key, intent.profile.triple, intent.profile.settings, intent.profile.expanded_model):
        raise Refusal(f"{request.unit_id}: the published profile differs from the launch intent")
    if not isinstance(pilot, NoPilotLaunch):
        _ = accounts.validate_unit_launch_account(intent)
        if check_capacity and intent.account.tool == "codex":
            _check_pilot_codex_capacity(intent.account.label)
    return DirectorAgent(profile.settings.model, Effort(profile.settings.effort),
                         models_registry.LaunchModelConfiguration(*snapshot))


def installed_pilot_commit(path: Path, intent: member_launch.UnitLaunchIntent,
                           ) -> models_registry.PendingRegistryCommit | models_registry.ConfirmedRegistryCommit:
    try:
        return models_registry.pilot_profile_commit(path, models_registry.PilotProfilePublication(
            intent.profile.key, intent.profile.triple, intent.intent_id))
    except OSError as error:
        raise Refusal(f"{intent.name}: profile publication is pending: {error}") from error


def _check_pilot_codex_capacity(label: str) -> None:
    from scripts.herdr import worker_panes
    from scripts.whoami import quota_state

    if quota_state.no_worker_mode():
        raise Refusal(f"pilot start deferred: {quota_state.NO_WORKER_START}")
    if held := worker_panes.start_hold(lambda: "codex", worker_panes.DestinationWorkerAccount(label)):
        raise Refusal(f"pilot start deferred: {held.refusal()}")


def check_pilot_codex_account(account: SelectableCodexAccount, settings: models_registry.LaunchSettings) -> None:
    """Check capacity and model support for the selected account."""
    _check_pilot_codex_capacity(account.label)
    try:
        catalog = codex_models_cache.read_models_cache(account.home / "models_cache.json")
    except codex_models_cache.ModelsCacheUnreadable as error:
        raise Refusal(f"{account.label}: cannot verify pilot model and effort from the models cache") from error
    for item in cast(list[object], catalog["models"]):
        if not isinstance(item, dict):
            continue
        model = cast(dict[str, object], item)
        levels = model.get("supported_reasoning_levels")
        if model.get("slug") != settings.model or model.get("visibility") != "list" or not isinstance(levels, list):
            continue
        if any(isinstance(level, dict) and cast(dict[str, object], level).get("effort") == settings.effort
               for level in cast(list[object], levels)):
            return
    raise Refusal(f"{account.label} does not support {settings.model} at {settings.effort}")


def save_director_intent(request: RequestedUnitLaunch, registry: Path,
                         prepared: UnitProfilePreparation, intent_id: str,
                         selected: ClaudeLaunchAccount | CodexWorkersAccount,
                         previous: member_launch.UnitLaunchIntent | member_launch.NoUnitLaunchIntent,
                         login: str, pilot: PilotLaunch | NoPilotLaunch,
                         ) -> member_launch.UnitLaunchIntent:
    from scripts.accounts import accounts

    family = prepared.profile.settings.kind
    label = accounts.numbered_account_label(selected.label, family)
    home = selected.home if isinstance(selected, accounts.CodexWorkersAccount) else selected.dir
    intent = member_launch.UnitLaunchIntent(
        intent_id, request.production.owner.id, request.unit_id, request.plan_cell,
        request.session_cwd.resolve(), prepared.owner.enrollment_revision, label, home.resolve(), prepared.profile, login,
        cast_worktree=request.worktree.resolve() if isinstance(request.source, UnitCast) else "")
    if isinstance(previous, member_launch.UnitLaunchIntent):
        # The saved revision identifies the settings of the first attempt.
        intent = replace(intent, profile=intent.profile._replace(revision=previous.profile.revision))
        record = staff.authority_snapshot()
        if not development_roles.is_test_kind(_unit_admission_kind(request.production, request.unit_id, record)):
            intent = replace(intent, enrollment_revision=previous.enrollment_revision)
        elif isinstance(prepared.owner, models_registry.EnrolledProfileOwner):
            row = record.by_id(staff.StaffId(prepared.owner.staff_id))
            if row is not None and pending_owner_opening(request, row, family):
                intent = replace(intent, enrollment_revision=previous.enrollment_revision)
    _ = accounts.validate_unit_launch_account(intent)
    if isinstance(previous, member_launch.UnitLaunchIntent) and previous != intent:
        raise Refusal(f"{request.unit_id}: the saved unit launch binding changed; use --drop-launch-intent to clear it")
    path = launch_intent_path(request)
    if not isinstance(pilot, NoPilotLaunch):
        locator = pilot_intent_locator(request.production.owner.id, request.unit_id)
        locator.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(locator, str(path) + "\n")
        if isinstance(pilot, NewPilotLaunch):
            assert isinstance(prepared.edit, models_registry.ConditionalProfileEdit)
            pilot = PendingPilotPublication(models_registry.freeze_pilot_preconditions(prepared.edit))
            path.parent.mkdir(parents=True, exist_ok=True)
            if not create_text_atomic(path, pilot_intent_text(intent, pilot)):
                raise Refusal(f"{request.unit_id}: another launch reserved this name")
        if isinstance(pilot, PendingPilotPublication):
            receipt = installed_pilot_commit(registry, intent)
            if isinstance(receipt, models_registry.PendingRegistryCommit):
                if not isinstance(prepared.owner, models_registry.ProspectiveUnitOwner):
                    raise Refusal(f"{request.unit_id}: another launch enrolled this unit")

                def current_owner() -> models_registry.ProspectiveUnitOwner:
                    return models_registry.prospective_unit_owner(
                        request.unit_id, request.production.owner.id, intent_id, staff.authority_snapshot())

                publication = models_registry.publish_pilot_profile(
                    registry, prepared.owner, intent.profile.triple, pilot.preconditions, current_owner)
                if publication.publication != models_registry.RegistryPublication.SHARED:
                    raise Refusal(f"{request.unit_id}: profile publication is pending: {publication.detail}")
                receipt = publication.receipt
            if isinstance(receipt, models_registry.PendingRegistryCommit):
                raise Refusal(f"{request.unit_id}: profile publication is pending on this host")
            write_text_atomic(path, pilot_intent_text(intent, ConfirmedPilotPublication(pilot.preconditions, receipt)))
        return intent
    saved = member_launch.save_unit_launch_intent(path, intent)
    if isinstance(prepared.edit, models_registry.ConditionalUnitRekey):
        def current_prospective_owner() -> models_registry.ProspectiveUnitOwner:
            return models_registry.prospective_unit_owner(
                request.unit_id, request.production.owner.id, intent_id, staff.authority_snapshot())
        publication = models_registry.apply_unit_rekey(prepared.edit, current_prospective_owner)
        if publication.publication == models_registry.RegistryPublication.UNCONFIRMED:
            raise Refusal(f"{request.unit_id}: profile publication is unconfirmed: {publication.detail}")
    return saved


def _is_excluded_standing_plan(production: Production, plan: Path) -> bool:
    source = production.checkout / plan
    if not source.is_file():
        return False
    lines = source.read_text(encoding="utf-8").splitlines()
    return (any(line.startswith("> **Standing:**") for line in lines)
            and git(production, "check-ignore", "-q", "--", plan.as_posix(), check=False).returncode == 0)


def preflight(request: RequestedUnitLaunch, selected: ClaudeLaunchAccount | CodexWorkersAccount, *,
              record: staff.StaffSnapshot | None = None, director: DirectorAgent | None = None) -> ReadyToLaunch:
    from scripts.accounts import accounts

    handoff: NoSessionHandoff | RunningSessionHandoff = NoSessionHandoff()
    resuming_opening = False
    source = request.source
    recovering_source = (isinstance(source, UnitCast) and bool(source.saved) and isinstance(request.session, ResumedSession)
                         and isinstance(request.session.handoff, ResumeStoppedSession) and record is not None
                         and record.by_current_session(request.session.session_id) is None)
    if isinstance(request.session, ResumedSession) and isinstance(selected, accounts.CodexWorkersAccount):
        session_id = request.session.session_id
        observed_codex = herdr.read_conversation(session_id, "codex")
        if isinstance(observed_codex, herdr.UnknownConversation):
            raise Refusal(observed_codex.reason)
        if recovering_source and isinstance(observed_codex, herdr.LiveConversation):
            raise Refusal(f"Session {session_id} now runs. Repeat the cast command.")
        resuming_opening = (isinstance(observed_codex, herdr.LiveConversation)
                            and pending_opening(request.production, request.unit, session_id, unit_kind=request.unit_kind))
        if isinstance(source, UnitCast) and isinstance(request.session.handoff, AttachRunningSession):
            if (not isinstance(source.launch, herdr.ForegroundLaunch) or not isinstance(observed_codex, herdr.LiveConversation)
                    or observed_codex.pids != (source.launch.pid,)):
                raise Refusal(f"{session_id}: cannot prove one live Codex source")
            handoff = RunningSessionHandoff(session_id, source.launch.pid, source.launch.process.started, source.account)
        elif isinstance(observed_codex, herdr.LiveConversation) and not resuming_opening:
            raise Refusal(f"session {session_id} already runs")
    elif isinstance(request.session, ResumedSession):
        session_id = request.session.session_id
        observed = sessions.session_liveness(session_id)
        if recovering_source and isinstance(observed, sessions.LiveSessionProcess):
            raise Refusal(f"Session {session_id} now runs. Repeat the cast command.")
        resuming_opening = (isinstance(observed, sessions.LiveSessionProcess)
                            and pending_opening(request.production, request.unit, session_id, unit_kind=request.unit_kind))
        if isinstance(observed, sessions.SessionLivenessUnknown):
            raise Refusal(f"cannot tell whether session {session_id} runs: {observed.reason}")
        if isinstance(request.session.handoff, AttachRunningSession):
            if isinstance(observed, sessions.SessionNotLive):
                raise Refusal(f"session {session_id} does not run; use --resume")
            handoff = attach_source(session_id, observed.pid)
        elif (isinstance(observed, sessions.LiveSessionProcess)
              and not resuming_opening):
            command = shlex.join(["agents", "cast", session_id, "unit", request.unit, "--showrunner", request.production.name])
            raise Refusal(f"session {session_id} already runs as pid {observed.pid}. Run {command}.")
    production = request.production
    record = staff.initial_snapshot() if record is None else record
    member = checked_unit_member(production, request.unit, record,
                                 identity=(session_staff.LiveSession(request.session.session_id)
                                           if isinstance(request.session, ResumedSession) else session_staff.NO_SESSION),
                                 allow_namesakes=request.allow_namesakes)
    if (isinstance(request.session, ResumedSession) and isinstance(selected, accounts.CodexWorkersAccount)
            and not isinstance(member, staff_sources.MemberFound) and not isinstance(source, UnitCast)):
        raise Refusal(f"{request.unit}: the Codex session has no unit binding")
    paths = document_paths(production)
    if isinstance(paths, LegacyProduction) and not production.doc.is_relative_to(production.checkout):
        raise Refusal("the production document must be inside its Git checkout")
    if isinstance(member, staff_sources.NoSuchMember):
        with staff.supplied_snapshot(record):
            require_serving_merge_unit(production, request.unit_type, paths)
    require_merge_branch(production)
    pending = worktrees.pending_checkout(request.worktree, production.checkout, request.branch)
    existing = row_is_present(request, member, record, pending=pending)
    plan_context: ProductionPlanRequired | ExistingConversationPlan = ProductionPlanRequired()
    if (isinstance(existing, ExistingUnitRow)
            and isinstance(request.session, ResumedSession)
            and request.plan_cell == existing.plan):
        plan_context = ExistingConversationPlan()
    if isinstance(request.session, ResumedSession) and isinstance(existing, ExistingUnitRow):
        if (request.session.cwd != existing.worktree.resolve() and not resuming_opening
                and not (isinstance(source, UnitCast) and source.saved)):
            raise Refusal(f"unit {request.unit} resumes in {request.session.cwd}; its staff row names {existing.worktree}")
        request = replace(request, worktree=existing.worktree, branch=existing.branch)
        pending = worktrees.pending_checkout(request.worktree, production.checkout, request.branch)
    launch = UnitLaunch(
        source=request.source, production=request.production,
        unit_kind=request.unit_kind,
        identity=UnitIdentity(request.unit, request.requested_name),
        branch=request.branch,
        worktree=request.worktree,
        plan=request.plan,
        port=request.port,
        session=request.session,
        timeout=request.timeout,
        responsibilities=request.responsibilities,
        unit_type=request.unit_type,
        allow_namesakes=request.allow_namesakes,
        code_mode=request.code_mode,
    )
    if not pending and launch.worktree.exists():
        git_exclude.require_untracked_ignored(launch.worktree, ".unit.toml", planned_pattern="/.unit.toml")
    plan_transition: NoPlanTransition | BriefToPlanTransition = NoPlanTransition()
    if isinstance(existing, ExistingUnitRow):
        mode = recorded_mode(launch, existing.plan)
        if mode != launch.mode_name and not (mode == "brief" and isinstance(launch.plan, PlanGiven)):
            # A standby or permanent unit takes no remit; it reads its mode from its record.
            retry = ["add_unit.py", "--production", production.name, launch.identity.unit]
            if mode == "plan":
                retry.append(existing.plan)
            elif mode == "brief":
                retry.append("<original words>")
            raise Refusal(f"unit {launch.identity.unit} was added in {mode} mode; "
                          + f"{launch.mode_name} mode cannot reuse its row; run {shlex.join(retry)}")
        if mode == launch.mode_name and existing.plan != launch.plan_cell:
            raise Refusal(f"unit {request.unit} Plan is {existing.plan!r}; expected {launch.plan_cell!r}")
        if mode == "brief" and isinstance(launch.plan, PlanGiven):
            plan_transition = BriefToPlanTransition()
    config = configuration_for(launch)
    launch = replace(launch, responsibilities=config.responsibilities,
                     port=SuppliedCell(str(config.port.number)) if isinstance(config.port, unit_config.AppPort) else launch.port)
    require_unit_worktree(production, launch.worktree, launch.branch)
    has_worktree = False if pending else worktree_on_branch(launch)
    local_branch = git(production, "show-ref", "--verify", "--quiet",
                       f"refs/heads/{request.branch}", check=False).returncode == 0
    if not has_worktree and ((local_branch and not pending) or remote_head(production, request.branch)):
        raise Refusal(f"branch {request.branch} already exists")
    if (isinstance(launch.plan, PlanGiven) and not launch.plan.path.is_absolute()
            and isinstance(plan_context, ProductionPlanRequired)):
        result = git(production, "show", f"{production.merge_branch}:{launch.plan.path.as_posix()}", check=False)
        valid_plan = result.returncode == 0 or _is_excluded_standing_plan(production, launch.plan.path)
        if not valid_plan:
            raise Refusal(f"plan {launch.plan.path} is missing on {production.merge_branch}")
    elif isinstance(launch.plan, BriefGiven) and (production.checkout / launch.plan.stub).exists():
        stub = production.checkout / launch.plan.stub
        content = stub.read_text(encoding="utf-8")
        sections = content.split("## Source\n\n", 1)
        saved_words = sections[1].split("\n\n", 1) if len(sections) == 2 else []
        if len(saved_words) != 2 or saved_words[1] != launch.plan.words + "\n":
            raise Refusal(f"stub plan {launch.plan.stub} already exists with different content")
    return ReadyToLaunch(launch, existing, director_agent(launch) if director is None else director, handoff, plan_transition)


def attach_source(session_id: str, pid: int) -> RunningSessionHandoff:
    """Require one live, attributed inventory identity before requesting its safe stop."""
    from scripts.agents import inventory

    processes = sessions.session_processes(session_id)
    if isinstance(processes, sessions.SessionLivenessUnknown):
        raise Refusal(f"cannot attach {session_id}: {processes.reason}")
    if processes.pids != (pid,):
        raise Refusal(f"cannot attach {session_id}: expected one process; pids found: {list(processes.pids)}")
    matches = [entry for entry in inventory.listing() if entry.session_id == session_id and entry.pid == pid]
    identities = {(entry.login, entry.proc_start) for entry in matches}
    if len(identities) != 1:
        raise Refusal(f"cannot attach {session_id}: source account is unclear in the shutdown inventory")
    login, proc_start = identities.pop()
    if not login or not proc_start:
        raise Refusal(f"cannot attach {session_id}: source account or process identity is unreadable")
    return RunningSessionHandoff(session_id, pid, proc_start, login)


def stop_for_attach(handoff: RunningSessionHandoff) -> None:
    from scripts.agents import stop_resume

    result = stop_resume.stop(handoff.session_id)
    if not isinstance(result, (stop_resume.Stopped, stop_resume.NotRunning)):
        reason = result.reason if isinstance(result, stop_resume.StopFailed) else "no local session tab"
        raise Refusal(f"attach stop did not finish for {handoff.session_id}: {reason}")


def require_stopped_session(handoff: RunningSessionHandoff) -> None:
    processes = sessions.session_processes(handoff.session_id)
    if isinstance(processes, sessions.SessionLivenessUnknown):
        raise Refusal(f"cannot attach {handoff.session_id}: {processes.reason}")
    old = sessions.process_liveness(handoff.pid, handoff.proc_start)
    if isinstance(old, sessions.SessionLivenessUnknown):
        raise Refusal(f"cannot attach {handoff.session_id}: {old.reason}")
    if processes.pids or isinstance(old, sessions.LiveSessionProcess):
        pids = sorted(set(processes.pids) | ({old.pid} if isinstance(old, sessions.LiveSessionProcess) else set()))
        raise Refusal(f"cannot attach {handoff.session_id}: processes still run after shutdown; pids found: {pids}")


def attached_pid(handoff: RunningSessionHandoff) -> int:
    processes = sessions.session_processes(handoff.session_id)
    if isinstance(processes, sessions.SessionLivenessUnknown):
        raise Refusal(f"ATTACH UNPROVEN for {handoff.session_id}: {processes.reason}")
    if len(processes.pids) != 1 or handoff.pid in processes.pids:
        raise Refusal(f"ATTACH UNPROVEN for {handoff.session_id}: expected one new process; "
                      + f"pids found: {list(processes.pids)}; old pid: {handoff.pid}")
    return processes.pids[0]


def finish_attach(handoff: StoppedSessionHandoff,
                  selected: ClaudeLaunchAccount, outcome: herdr.PromptSubmitOutcome, timeout: float) -> int:
    del selected
    from scripts.agents import restart

    if isinstance(outcome, herdr.PromptNotSubmitted):
        raise Refusal(f"ATTACH UNPROVEN for {handoff.session_id}: {outcome.reason}")
    confirmed = restart.wait_for_confirmation(frozenset({handoff.session_id}), timeout)
    if handoff.session_id not in confirmed.live_ids:
        raise Refusal(f"ATTACH UNPROVEN for {handoff.session_id}: session did not return")
    return attached_pid(handoff.source)


def write_stub(request: UnitLaunch) -> None:
    if not isinstance(request.plan, BriefGiven):
        return
    path = request.production.checkout / request.plan.stub
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(request.production.zone).strftime("%Y-%m-%d %H:%M %Z")
    header = f"# {request.identity.session}\n\n"
    source = f"## Source\n\n{stamp}\n\n{request.plan.words}\n"
    write_text_atomic(path, header + source)


def remote_head(production: Production, branch: str) -> str:
    result = git(production, "ls-remote", "--heads", "origin", branch)
    return result.stdout.split()[0] if result.stdout.strip() else ""


def commit_paths(production: Production, paths: list[Path], message: str, *, allow_empty: bool = False) -> bool:
    """Publish on main. A separate merge branch keeps the commit until its next merge."""
    relative_paths = [str(path.relative_to(production.checkout) if path.is_absolute() else path)
                      for path in paths]
    if production.merge_branch == "main":
        try:
            return main_publish.publish_paths(production.checkout, relative_paths, message, allow_empty=allow_empty)
        except (land_main.LandError, OSError) as error:
            raise main_publish.Refusal(str(error)) from error
    status = git(production, "status", "--porcelain", "--", *relative_paths).stdout if relative_paths else ""
    if status:
        _ = git(production, "add", "--", *relative_paths)
        _ = git(production, "commit", "--only", "-m", message, "--", *relative_paths)
    elif allow_empty:
        _ = git(production, "commit", "--allow-empty", "--only", "-m", message)
    else:
        return False
    return True


def commit_unit(request: UnitLaunch,
                plan_transition: NoPlanTransition | BriefToPlanTransition) -> None:
    """Commit a brief's stub plan, or record a brief's switch to its plan, on the merge branch."""
    message = f"production({request.production.name}): add unit {request.identity.unit} ({request.mode_name})"
    if isinstance(request.plan, BriefGiven):
        _ = commit_paths(request.production, [request.production.checkout / request.plan.stub], message)
    elif isinstance(plan_transition, BriefToPlanTransition):
        _ = commit_paths(request.production, [], message, allow_empty=True)


def admission_ref(production: Production) -> str:
    """Keep unpublished settings commits out of unit branches."""
    return "origin/main" if production.merge_branch == "main" else production.merge_branch


def ensure_worktree(request: UnitLaunch) -> None:
    """Create the unit's worktree on its own branch and push nothing.

    The unit director's first checkpoint push puts the branch on origin and sets its upstream
    (user, 2026-10-08).
    """
    production = request.production
    worktree = request.worktree
    require_unit_worktree(production, worktree, request.branch)
    word = build_folders.repo_word(production.checkout)
    layout = worktrees.unit_checkout_output(worktree, word, request.identity.unit)
    try:
        _ = worktrees.create_checkout(
            worktree, production.checkout, build_folders.NewWorktreeBranch(request.branch, admission_ref(production)),
            layout, owner=request.identity.unit, merge_branch=production.merge_branch,
            allow_existing=True, record_adoption=True)
    except (worktree_records.Refused, worktrees.UnknownRepoWord) as error:
        raise Refusal(str(error)) from error
    if isinstance(request.plan, PlanGiven) and not request.plan.path.is_absolute():
        destination = worktree / request.plan.path
        if not destination.exists():
            if _is_excluded_standing_plan(production, request.plan.path):
                destination.parent.mkdir(parents=True, exist_ok=True)
                write_text_atomic(destination, (production.checkout / request.plan.path).read_text(encoding="utf-8"))
            else:
                _ = git(production, "-C", str(worktree), "restore", f"--source={production.merge_branch}",
                        "--worktree", "--", request.plan.path.as_posix())
    if (production.checkout / ".claude/config/berth.toml").exists():
        key = f"branch.{request.branch}.cargoBerthTarget"
        current = git(production, "config", "--get", key, check=False).stdout.strip()
        if current != production.merge_branch:
            _ = git(production, "config", key, production.merge_branch)


def prompt_for(request: UnitLaunch) -> str:
    production = request.production
    doc = str(production.doc)
    command = staff.unit_command(request.unit_type)
    # The showrunner's address is written nowhere: a unit looks it up, since a restart changes it.
    # It is the session on this machine, so no other session of the same name can be meant.
    showrunner = ("the showrunner, whose `SendMessage` address `~/.claude/scripts/lib/py "
                  f"~/.claude/scripts/production/showrunners.py address {production.name}` prints (look it up "
                  "before each message: it changes when the showrunner restarts)")
    if isinstance(request.plan, Standby):
        kept = " You are permanent: wrap never retires you." if request.plan.permanent else ""
        place = (f" Work only in your worktree {request.worktree}, branch {request.branch}. "
                 + "Do nothing until the showrunner sends you work.")
        prompt = (f"You are {request.identity.unit} in production {production.name} (doc {doc}), under "
                  f"{showrunner}, on standby.{kept}{place}")
        if request.unit_type != "direct":
            prompt += f" Load {command} before waiting for orders."
        return prompt
    plan = request.plan_path.as_posix()
    if isinstance(request.session, ResumedSession):
        plan = str(request.worktree / request.plan_path)
        identity = (f"You are now {request.identity.unit} in production {production.name} (doc {doc}), under "
                    f"{showrunner}. Work only in your worktree {request.worktree}, "
                    f"branch {request.branch}, and name in every Work Order the worktree and branch "
                    "git reports at dispatch.")
        return f"{identity} Run {command} {plan}."
    if isinstance(request.plan, PlanGiven):
        return f"{command} {plan}"
    return (f"You are {request.identity.unit} in production {production.name} (doc {doc}), under "
            f"{showrunner}. Work only in your worktree {request.worktree}, "
            f"branch {request.branch}, and name in every Work Order the worktree and branch git reports "
            f"at dispatch. Your plan {plan} holds only the "
            f"user's words. Write the full phased plan there, send it to the showrunner, and wait for its "
            f"approval before you run {command} {plan}.")


def attach_hint(request: UnitLaunch) -> str:
    """Where the user finds the unit: its tab in the production's workspace of the shared session."""

    production = request.production
    tab = request.identity.session
    return herdr.attach_hint(production.name, tab)


def host_session_name(request: UnitLaunch) -> str:
    """Name the unit destination from its production and staff name."""

    production_name = request.production.name
    name = request.identity.session
    return herdr.generated_session_name(unit_names.branch(production_name, name))


@dataclass(frozen=True)
class VerifiedDirectorPane:
    place: herdr.HerdrPlace
    transcript: herdr.SessionTranscript


@dataclass(frozen=True)
class VerifiedCodexLaunch(VerifiedDirectorPane):
    launch: pane_launch.CurrentLaunch
    arguments: list[str]


class UnitAdmissionOptions(TypedDict, total=False):
    allow_namesakes: bool
    unit_process: staff.UnitProcess


class UnitLaunchOptions(TypedDict, total=False):
    test_role: bool
    retained_owner: staff.StaffRow
    kept: KeptClaudeStart


def verify_codex_director(place: herdr.HerdrPlace, home: Path, folder: Path,
                          settings: models_registry.LaunchSettings, *,
                          moved_from: herdr.ExistingPane | None = None) -> VerifiedCodexLaunch:
    """Read the exact foreground process before publishing its staff owner."""
    client = herdr.Herdr(place.session)
    entry = client.codex_launch(place.pane)
    pid, started = entry.get("pid"), entry.get("proc_start", "")
    if pid is None or not started or Path(entry["cwd"]).resolve() != folder.resolve():
        raise Refusal("the Codex pane does not prove the launch folder and process")
    expected_panes = {place.pane}
    if moved_from is None:
        process = pane_reader.native_process(pid, "codex")
    else:
        # The process can retain its original pane ID. Prove the foreground on the saved terminal.
        observed = client.pane_agent_process(place.pane, moved_from.terminal)
        process = client.native_pane_process(place.pane, "codex", pane_reader.PROGRAM_TIMEOUT_SECONDS)
        if (observed.pid != pid or not isinstance(observed.start_ticks, int)
                or client.pane_agent_process(place.pane, moved_from.terminal) != observed):
            raise Refusal("the Codex process changed during the pane move")
        expected_panes.add(moved_from.pane)
    if (process.current_identity != entry["session_id"] or process.started != started
            or process.environment.get("HERDR_PANE_ID") not in expected_panes
            or process.environment.get("HERDR_SESSION", "default") != place.session):
        raise Refusal("the Codex process changed before admission")
    arguments = pane_record.process_arguments(pid)
    pane_record.verify_native_profile(settings, arguments, process.environment, home)
    return VerifiedCodexLaunch(place, herdr.SessionTranscript(home, process.current_identity), entry, arguments)


def codex_opening_recipient(pane: VerifiedCodexLaunch, terminal: str) -> herdr.ClaimedPromptRecipient:
    """Bind the opening to the verified Codex process and terminal."""
    client = herdr.Herdr(pane.place.session)
    generation = client.pane_agent_process(pane.place.pane, terminal)
    started = pane.launch.get("proc_start", "")
    if generation.pid != pane.launch.get("pid") or not isinstance(generation.start_ticks, int) or not started:
        raise Refusal(f"{pane.place.pane}: the Codex opening recipient changed")
    native = pane_reader.native_process(generation.pid, "codex")
    if native.started != started or native.current_identity != pane.transcript.session_id:
        raise Refusal(f"{pane.place.pane}: the Codex opening recipient changed")
    return herdr.ClaimedPromptRecipient(terminal, herdr.PromptRecipientProcess(generation.pid, started), generation)


def submit_codex_director(pane: VerifiedDirectorPane, text: str, at: datetime, timeout_ms: int, *,
                          claimed_recipient: herdr.ClaimedPromptRecipient, may_type: bool = True,
                          before_type: Callable[[], None] | None = None) -> herdr.PromptSubmitOutcome:
    from scripts.agents.stop_resume import CodexProducerPromptCursor

    cursor = CodexProducerPromptCursor(pane.transcript, at)
    opening = herdr.OpeningPrompt(text, pane.transcript, cursor=cursor, may_type=may_type, codex=True,
                                  claimed_recipient=claimed_recipient, before_type=before_type)
    return herdr.Herdr(pane.place.session).submit_opening_prompt(pane.place.pane, opening, at, timeout_ms)


def codex_opening_receipt(transcript: herdr.SessionTranscript, text: str, at: datetime) -> herdr.PromptSubmitOutcome:
    from scripts.agents.stop_resume import CodexProducerPromptCursor

    return CodexProducerPromptCursor(transcript, at).submitted_prompt(text)


def require_claude_director(request: UnitLaunch, transcript: herdr.SessionTranscript,
                            settings: models_registry.LaunchSettings) -> None:
    """Require the Claude bridge and native profile before publishing the owner."""
    bridge = isinstance(read_pilot_approval(launch_intent_path(request)), NoPilotLaunch)
    prove_claude_director(transcript, settings, request.timeout, bridge=bridge)


def prove_claude_director(transcript: herdr.SessionTranscript, settings: models_registry.LaunchSettings,
                          timeout: float, *, bridge: bool) -> None:
    """Check the bridge on the same Claude process that owns the opening."""
    deadline = time.monotonic() + timeout
    while True:
        live = [row for row in sessions.running_sessions() if row["sessionId"] == transcript.session_id]
        if len(live) == 1 and (not bridge or sessions.remote_control(live[0]) == "active"):
            pid = live[0]["pid"]
            started = live[0].get("procStart", "")
            process = pane_reader.native_process(pid, "claude")
            if process.current_identity != transcript.session_id or (started and started != process.started):
                raise Refusal(f"{transcript.session_id}: the Claude process changed before admission")
            pane_record.verify_native_profile(settings, pane_record.process_arguments(pid), process.environment,
                                              transcript.config_dir)
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            reason = "/remote-control did not become active" if bridge else "the Claude process is unavailable"
            raise Refusal(f"{transcript.session_id}: {reason}")
        time.sleep(min(0.5, remaining))


def publish_unit_director(request: UnitLaunch, transcript: herdr.SessionTranscript, unit_type: staff.UnitType,
                          at: datetime, intent: member_launch.UnitLaunchIntent | member_launch.NoUnitLaunchIntent,
                          *, check_process: Callable[[], None] | None = None,
                          unit_process: staff.UnitProcess | None = None,
                          ) -> None:
    if isinstance(intent, member_launch.UnitLaunchIntent):
        _ = verify_unit_profile(request, intent, check_capacity=False)
        if intent.account.tool == "claude":
            require_claude_director(request, transcript, intent.profile.settings)
    admission: UnitAdmissionOptions = {"allow_namesakes": True} if request.allow_namesakes else {}
    if unit_process is not None:
        admission["unit_process"] = unit_process
    if (isinstance(intent, member_launch.UnitLaunchIntent) and request.unit_kind is not None
            and development_roles.is_test_kind(request.unit_kind) and development_roles.is_test_kind(request.production.owner.kind)):
        path = launch_intent_path(request)
        pilot = read_pilot_approval(path, reservation=True)
        if isinstance(pilot, ConfirmedPilotPublication):
            record = staff.authority_snapshot()
            key = registry_rows.RoleKey("unit", (request.production.owner.name, request.unit_id), "model").encoded()
            enrolled = record.by_current_session(transcript.session_id)
            if (enrolled is not None and enrolled.kind == request.unit_kind and enrolled.name == request.unit_id
                    and enrolled.parent == staff.ReportsTo(request.production.owner.id)):
                write_text_atomic(path, pilot_intent_text(intent, pilot, admitted_owner=enrolled.id))
            elif (enrolled is None and record.completeness is staff.StaffCompleteness.COMPLETE
                  and key not in record.retired_test_model_keys):
                fields = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
                fields.update(pilot_pending_owner=transcript.session_id, pilot_retirement_key=key)
                write_text_atomic(path, json.dumps(fields, sort_keys=True) + "\n")
    if check_process is not None:
        check_process()
    started = staff.native_id(transcript.session_id)
    member = _unit_member(request.production, request.unit_id, staff.initial_snapshot(), "")
    if member is not None and member.current_session != started and _gives_row_to_start(request, member):
        family = intent.account.tool if isinstance(intent, member_launch.UnitLaunchIntent) else "claude"
        _ = replace_start_session(member, started, family, transcript.config_dir)
    _replaced_brief_record(request).unlink(missing_ok=True)
    row = ensure_staff_unit(request.production, request.unit_id,
        worktree=staff.PresentWorktree(remote.local_machine(), request.worktree.resolve()),
        runtime_id=transcript.session_id, unit_type=unit_type, **admission)
    if isinstance(intent, member_launch.UnitLaunchIntent):
        # Staff already holds the unit. Save its ID before publication can lose its reply.
        path = launch_intent_path(request)
        pilot = read_pilot_approval(path, reservation=True)
        if isinstance(pilot, ConfirmedPilotPublication):
            write_text_atomic(path, pilot_intent_text(intent, pilot, admitted_owner=row.id))
        row = staff.set_home(row.id, staff.SessionHome(intent.home))
        if check_process is not None:
            check_process()
        row = staff.publish_owner(row, row.current_session, intent.account.tool, remote.local_machine(), started_at=at,
                                  unit_process=unit_process)
    if isinstance(request.code_mode, staff.CodeMode):
        _ = staff.set_code_mode(row.id)


def codex_director_arguments(settings: models_registry.LaunchSettings, folder: Path, resume: str,
                             fields: dict[str, str]) -> list[str]:
    """Bind the first turn to the new process through its launch arguments."""
    options = member_launch.codex_command(settings=settings, trust_folder=folder, operation="start").arguments
    marker = f"profiles.unit_launch_{uuid4().hex}.model={json.dumps(settings.model)}"
    fields["launch_marker"] = marker
    options.extend(("-c", marker))
    if resume:
        options.extend(("resume", resume))
    else:
        fields["first_turn_prompt"] = conf.read("direct").text("worker_first_turn_text")
        options.extend(("--", fields["first_turn_prompt"]))
    return options


# A start can read a private model configuration. The new session and the sessions that it starts read the live one.
CODEX_LAUNCH_REMOVALS = frozenset({"MODELS_CONFIG_FILE"})


def launch_codex_director(space: str, name: str, agent: str, folder: Path, prompt: str, home: Path,
                          settings: models_registry.LaunchSettings, environment: dict[str, str],
                          configured: member_launch.ConfiguredLaunch, timeout_ms: int,
                          publish: Callable[[herdr.SessionTranscript], object], *,
                          resume: str = "",
                          remember_pending: Callable[[herdr.HerdrPlace, datetime, dict[str, str]], None] | None = None,
                          bind_recipient: Callable[[herdr.ClaimedPromptRecipient], None] | None = None,
                          before_type: Callable[[], None] | None = None,
                          opening_receipt: herdr.PromptSubmitted | None = None) -> herdr.PromptSubmitOutcome:
    """Start a director and confirm its opening in the native Codex transcript."""
    host = herdr.shared_session()
    at = datetime.now(UTC)
    _ = herdr.start_server(host, timeout_ms)
    fields = {"resume": resume}
    if resume:
        options = member_launch.codex_command(settings=settings, trust_folder=folder, operation="start").arguments
        options.extend(("resume", resume))
    else:
        options = codex_director_arguments(settings, folder, resume, fields)
    launched = herdr.launch_agent(host, space, name, str(folder), environment, kind="codex", agent=agent,
        agent_arguments=options, opening=herdr.NoOpeningPrompt(),
        timeout_ms=timeout_ms, unset_environment=CODEX_LAUNCH_REMOVALS, configured=configured)
    if isinstance(launched, herdr.nix_env.Refused):
        raise Refusal(launched.reason)
    place = herdr.HerdrPlace(host, launched.pane)
    if remember_pending is not None and not isinstance(launched.outcome, herdr.AgentNotStarted):
        remember_pending(place, at, fields)
    if isinstance(launched.outcome, herdr.PromptNotSubmitted):
        return launched.outcome
    terminal = herdr.Herdr(place.session).command_terminal(place.pane)
    if resume:
        pane = verify_codex_director(place, home, folder, settings)
        if pane.transcript.session_id != resume:
            raise Refusal(f"{resume}: the Codex pane resumed another session")
    else:
        fields.update(pane=place.pane, terminal=terminal)
        pane, _ = complete_codex_first_turn(herdr.Herdr(host), fields, home, folder, settings, timeout_ms / 1000, name)
    recipient = codex_opening_recipient(pane, terminal)
    if bind_recipient is not None:
        bind_recipient(recipient)
    _ = publish(pane.transcript)
    if opening_receipt is not None:
        return opening_receipt
    return submit_codex_director(pane, prompt, at, timeout_ms, claimed_recipient=recipient, before_type=before_type)


def launch_codex_unit(request: UnitLaunch, intent: member_launch.UnitLaunchIntent, prompt: str,
                      environment: dict[str, str], pending: Path, launched_at: datetime
                      ) -> herdr.PromptSubmitOutcome:
    """Save the pane claim before Herdr starts Codex."""
    fields = read_opening(pending)
    resume = (request.session.session_id if isinstance(request.session, ResumedSession) else "")
    resume = fields.get("resume", resume)
    host = fields.get("herdr_session") or herdr.shared_session()
    timeout_ms = int(request.timeout * 1000)
    _ = herdr.start_server(host, timeout_ms)
    client = herdr.Herdr(host)
    prepared = herdr.prepare_session_environment(resume, str(request.session_cwd), environment,
                                                CODEX_LAUNCH_REMOVALS)
    if isinstance(prepared, herdr.nix_env.Refused):
        raise Refusal(prepared.reason)
    if not fields.get("pane"):
        pane = client.open_tab(request.production.name, request.identity.session, str(prepared.directory), prepared.env)
        if not fields:
            fields = {"session_id": "", "unit_type": request.unit_type, "prompt": prompt, "resume": resume,
                      "launched_at": launched_at.isoformat()}
        fields.update(herdr_session=host, pane=pane, terminal=client.command_terminal(pane))
    elif not fields.get("session_id"):
        fields["launched_at"] = launched_at.isoformat()
        _ = fields.pop("first_turn_pid", None)
        _ = fields.pop("first_turn_start", None)
    options = codex_director_arguments(intent.profile.settings, prepared.directory, resume, fields)
    write_text_atomic(pending, json.dumps(fields) + "\n")
    launched = herdr.launch_prepared_agent(host, herdr.ExistingPane(fields["pane"], fields["terminal"]),
        prepared, "codex", options, herdr.NoOpeningPrompt(), timeout_ms,
        agent=host_session_name(request), client=client, configured=intent.launch())
    if isinstance(launched.outcome, herdr.PromptNotSubmitted):
        return launched.outcome
    if launched.pane != fields["pane"]:
        if client.command_terminal(launched.pane) != fields["terminal"]:
            raise Refusal("the Codex launch did not use the claimed terminal")
        _ = fields.setdefault("original_pane", fields["pane"])
        fields["pane"] = launched.pane
        write_text_atomic(pending, json.dumps(fields) + "\n")
    return complete_claimed_codex_unit(request, intent, client, pending, fields)


def launch_session(
    request: UnitLaunch,
    director: DirectorAgent,
    prompt: str,
    selected: ClaudeLaunchAccount | CodexWorkersAccount,
    *,
    target: str = "",
    model: str = "",
    autocompact_window: str = "",
    intent: member_launch.UnitLaunchIntent | member_launch.NoUnitLaunchIntent = member_launch.NO_UNIT_LAUNCH_INTENT,
    retained_owner: staff.StaffRow | None = None,
    test_role: bool = False,
    kept: KeptClaudeStart | None = None,
) -> herdr.PromptSubmitOutcome:
    """Start the selected director in a tab of the shared Herdr session."""
    from scripts.accounts import accounts
    from scripts.agents.launch_names import LaunchNames
    from scripts.whoami.account import named_account_environment

    environment = {"ENABLE_TOOL_SEARCH": "true"}
    configuration = (models_registry.optional_launch_snapshot()
                     if isinstance(director.configuration, models_registry.FreshLaunchConfiguration)
                     else director.configuration)
    environment = configuration.environment(environment)
    owner = (retained_owner if isinstance(request.session, ResumedSession) and retained_owner is not None
             and retained_owner.current_session == request.session.session_id else None)
    if owner is not None:
        from scripts.direct import phase_reservation

        environment.update(phase_reservation.retained_phase_environment(owner))
    launched_at = None
    if isinstance(intent, member_launch.UnitLaunchIntent):
        launched_at = datetime.now(UTC)
        _ = verify_unit_profile(request, intent, check_capacity=True)
        environment[member_launch.UNIT_LAUNCH_INTENT_ENV] = str(launch_intent_path(request))

    if isinstance(selected, accounts.CodexWorkersAccount):
        assert isinstance(intent, member_launch.UnitLaunchIntent) and launched_at is not None
        pending = request.opening
        pending.parent.mkdir(parents=True, exist_ok=True)
        return launch_codex_unit(request, intent, prompt, environment, pending, launched_at)

    if target:
        if target != selected.label:
            raise Refusal("resume target must match the selected group account")
        prepared = accounts.prepared_account(selected.label, resume=True)
        if isinstance(prepared, accounts.AccountRefused):
            raise Refusal(prepared.reason)
        environment.update(prepared.variables)
        for key in prepared.remove:
            _ = environment.pop(key, None)
    else:
        environment.update(named_account_environment(selected.dir))
    if owner is None:
        record = staff.initial_snapshot()
        owner = record.by_id(staff.StaffId(request.unit_id))
        if owner is None and isinstance(request.session, ResumedSession) and not test_role:
            owner = record.by_current_session(request.session.session_id)
    kept_launch = kept.launch(selected.label) if kept is not None else None
    configured = (intent.launch() if isinstance(intent, member_launch.UnitLaunchIntent) else
                  kept_launch if kept_launch is not None else
                  member_launch.configured_launch(owner.id, resume_family="claude")
                  if owner is not None and development_roles.base_kind(owner.kind) == "unit"
                  else member_launch.director_launch("unit", test_role=test_role, settings=_claude_unit_settings(
                      request, models_registry.current_launch_snapshot())))
    if model and model != configured.model:
        print(f"{request.identity.unit}: configured {configured.account.label}, {configured.model}, {configured.effort}. "
              + "Use /set_model, then restart to change the model or effort.", file=sys.stderr)
    arguments = configured.arguments()
    session_id = (request.session.session_id if isinstance(request.session, ResumedSession)
                  else kept.session_id if kept is not None else "")
    if session_id:
        arguments.extend(["--resume", session_id])
    window_owner = unit_profile_owner(request.production, request.unit_id, staff.initial_snapshot(), "compact-window")
    arguments.extend(models_registry.compact_window_arguments(
        "unit", configuration=configuration, unit_window=autocompact_window, profile_owner=window_owner))
    saved_name = request.identity.session
    session_name = LaunchNames.read().name(session_id, saved_name)
    if isinstance(request.code_mode, staff.CodeMode):
        environment = code_mode.launch_environment(request.code_mode, environment)
        code_mode.ensure_launch(environment)
    remote_control = (isinstance(intent, member_launch.NoUnitLaunchIntent)
                      or isinstance(read_pilot_approval(launch_intent_path(request)), NoPilotLaunch))
    arguments.extend([*code_mode.launch_form(request.code_mode, session_name, remote_control=remote_control), "--settings", '{"disableAgentView": true}'])
    timeout_ms = int(request.timeout * 1000)
    pending = request.opening
    pending.parent.mkdir(parents=True, exist_ok=True)

    def published(transcript: herdr.SessionTranscript) -> None:
        at = launched_at or datetime.now(UTC)
        fields = {
            "session_id": transcript.session_id, "unit_type": request.unit_type,
            "prompt": prompt, "launched_at": at.isoformat(), "config_dir": str(transcript.config_dir),
            "model": configured.model, "effort": configured.effort, "service_tier": configured.service_tier,
        }
        write_text_atomic(pending, json.dumps(fields) + "\n")
        publish_unit_director(request, transcript, request.unit_type, at, intent)

    host = herdr.shared_session()
    _ = herdr.start_server(host, timeout_ms)
    production = request.production
    transcript = herdr.SessionTranscript(selected.dir, session_id)
    confirmed = read_opening(pending).get("prompt_confirmed_at") if isinstance(request.source, UnitCast) else ""
    with member_launch.bind_kept_launch(kept_launch) as binding:
        launched = herdr.launch_agent(host, production.name,
            session_name, str(request.session_cwd), {**environment, **binding}, kind="claude", agent=host_session_name(request),
            agent_arguments=arguments, opening=herdr.NoOpeningPrompt() if confirmed else herdr.OpeningPrompt(prompt, transcript, published),
            timeout_ms=timeout_ms, configured=configured)
    if isinstance(launched, herdr.nix_env.Refused):
        raise Refusal(launched.reason)
    outcome = launched.outcome
    if confirmed and isinstance(outcome, herdr.PromptSubmissionNotRequired):
        publish_unit_director(request, transcript, request.unit_type, launched_at or datetime.now(UTC), intent)
        outcome = herdr.PromptSubmitted(datetime.fromisoformat(confirmed))
    if isinstance(outcome, herdr.PromptSubmitted) and outcome.publication_error is None:
        _complete_opening(request, launched.pane)
    return outcome if isinstance(outcome, (herdr.PromptSubmitted, herdr.PromptNotSubmitted)) else herdr.PromptNotSubmitted("launcher returned no submit proof")


def _unit_state_folder(production: Production, directory: str, unit_kind: staff.Kind | None) -> Path:
    """Use the parent kind only when the caller has no unit record."""
    folder = unit_git_dir(production) / directory
    if development_roles.is_test_kind(unit_kind if unit_kind is not None else production.owner.kind):
        folder /= production.owner.id
    return folder


def opening_record(production: Production, unit: str, *, unit_kind: staff.Kind | None = None) -> Path:
    return _unit_state_folder(production, "add-unit-openings", unit_kind) / f"{unit}.json"


def _move_legacy_opening(production: Production, unit: str, record: staff.StaffSnapshot, unit_kind: staff.Kind) -> None:
    """Move an older opening only when Staff confirms its session and production."""
    target = opening_record(production, unit, unit_kind=unit_kind)
    legacy = target.parent.parent / target.name
    if target.exists() or not legacy.exists():
        return
    fields = read_opening(legacy)
    native = fields.get("session_id") or fields.get("resume")
    member = record.by_member_reference(native) if native else None
    clear = shlex.join(["rm", "--", str(legacy)])
    recovery = ("Confirm that the original launch stopped and no production needs this opening. "
                + f"Then run {clear} and repeat Add Unit.")
    if member is None:
        if not native or _retired_pilot_opening(production, unit, record, legacy_identity=native) != target:
            raise Refusal(f"{legacy}: cannot verify the production for the pending opening. "
                          + f"Staff cannot identify the original owner. {recovery}")
    else:
        family = member.ownership.family if isinstance(member.ownership, staff.RecordedOwnership) else ""
        if not _opening_matches_owner(native, member, family):
            raise Refusal(f"{legacy}: cannot verify the production for the pending opening. "
                          + f"The saved session does not match the Staff owner. {recovery}")
        if (not development_roles.is_test_kind(member.kind) or development_roles.base_kind(member.kind) != "unit"
                or member.parent != staff.ReportsTo(production.owner.id) or unit not in member.current_and_former_names):
            return
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = legacy.rename(target)


def pending_opening(production: Production, unit: str, session_id: str, *,
                    unit_kind: staff.Kind | None = None) -> bool:
    """Whether this unit still owes an opening to the named conversation."""
    fields = read_opening(opening_record(production, unit, unit_kind=unit_kind))
    return (fields.get("session_id") or fields.get("resume")) == session_id


def pending_owner_opening(request: UnitLaunchConfiguration, row: staff.StaffRow, family: str) -> bool:
    """Match a pending opening to its admitted owner after a Codex session handoff."""
    fields = read_opening(request.opening)
    identity = fields.get("session_id") or fields.get("resume")
    return _opening_matches_owner(identity, row, family)


def _opening_matches_owner(identity: str | None, row: staff.StaffRow, family: str) -> bool:
    return identity == row.current_session or (family == "codex" and identity == row.id)


def read_opening(path: Path) -> dict[str, str]:
    try:
        return cast(dict[str, str], json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}


class NoPendingOpening(NamedTuple):
    """No live conversation still needs this saved opening."""


class EnrolledCodexConversationRunning(Refusal):
    """The enrolled unit must stop before recovery can continue."""


def require_stopped_codex_unit(unit: str, enrolled: staff.StaffRow) -> None:
    identity = enrolled.current_session
    observed = herdr.read_conversation(identity, "codex")
    if isinstance(observed, herdr.UnknownConversation):
        raise Refusal(f"{identity}: {observed.reason}")
    if isinstance(observed, herdr.StoppedConversation):
        return
    detail = f"{unit}: the enrolled Codex conversation still runs as {identity}."
    if len(observed.pids) > 1:
        raise EnrolledCodexConversationRunning(f"{detail} More than one process hosts this conversation.")
    if not observed.pids:
        raise EnrolledCodexConversationRunning(
            f"{unit}: the Codex account daemon still holds conversation {identity}. "
            + "A connection may still have it open. "
            + "Repeat Add Unit after the last session that uses it ends.")
    command = shlex.join(["agents", "stop", enrolled.id])
    raise EnrolledCodexConversationRunning(f"{detail} Run {command} to stop the enrolled unit. Then repeat Add Unit.")


def _forget_start_process(fields: dict[str, str], *, pane: bool) -> None:
    """Remove the process marks of a stopped Codex start. Remove its pane when the pane is gone."""
    for key in ("first_turn_pid", "first_turn_start", "launch_marker", "first_turn_prompt",
                *(("pane", "terminal", "original_pane") if pane else ())):
        _ = fields.pop(key, None)


def reopen_stopped_codex_claim(request: UnitLaunch, intent: member_launch.UnitLaunchIntent, pending: Path,
                              fields: dict[str, str], enrolled: staff.StaffRow) -> herdr.PromptSubmitOutcome | NoPendingOpening:
    """Keep the saved opening and resume the stopped Staff session in a new pane."""
    retained = enrolled.current_session
    claimed = fields.get("session_id") or fields.get("resume")
    if claimed and claimed != retained:
        observed = herdr.read_conversation(claimed, "codex")
        if isinstance(observed, herdr.UnknownConversation):
            raise Refusal(f"{claimed}: {observed.reason}")
        if isinstance(observed, herdr.LiveConversation):
            raise Refusal(f"{claimed}: the earlier claimed Codex conversation still runs")
    if fields.get("prompt_attempted") == "yes" and "prompt_confirmed_at" not in fields:
        transcript = herdr.SessionTranscript(intent.home, claimed or retained)
        receipt = codex_opening_receipt(transcript, fields["prompt"], datetime.fromisoformat(fields["launched_at"]))
        if isinstance(receipt, herdr.PromptSubmitted):
            fields["prompt_confirmed_at"] = receipt.at.isoformat()
        elif isinstance(request.source, UnitCast):
            del fields["prompt_attempted"]
        else:
            return receipt
    _ = fields.setdefault("unit_type", request.unit_type)
    _ = fields.setdefault("launched_at", datetime.now(UTC).isoformat())
    if "prompt" not in fields:
        fields["prompt"] = prompt_for(request)
    if not claimed and fields.get("prompt_attempted") != "yes":
        fields["prompt"] = codex_unit_opening_prompt(fields)
    _forget_start_process(fields, pane=True)
    if (development_roles.is_test_kind(enrolled.kind) and enrolled.id != retained
            and enrolled.parent == staff.ReportsTo(request.production.owner.id) and enrolled.name == request.unit_id
            and isinstance(enrolled.ownership, staff.RecordedOwnership) and enrolled.ownership.family == "codex"):
        fields.update(handoff_owner=enrolled.id, handoff_session=retained, handoff_intent=intent.intent_id)
    fields.update(session_id=retained, resume=retained)
    write_text_atomic(pending, json.dumps(fields) + "\n")
    return NoPendingOpening()


def saved_unit_type(fields: Mapping[str, object]) -> staff.UnitType:
    """Read the saved operation type; older records used the direct command."""
    value = fields.get("unit_type", "direct")
    if value not in staff.UNIT_TYPES:
        raise Refusal("pending admission has invalid unit_type")
    return value


def codex_unit_opening_prompt(fields: Mapping[str, str]) -> str:
    command_file = staff.unit_command(saved_unit_type(fields)).removeprefix("/").replace(":", "/")
    return f"Read ~/.claude/commands/{command_file}.md in full.\n\n{fields['prompt']}"


def _require_empty_input(place: herdr.HerdrPlace, *, codex: bool) -> None:
    client = herdr.Herdr(place.session)
    activity = client.readiness(place.pane)
    composer = client.composer(place.pane, codex=codex)
    if (not activity["agent_status"].idle or not activity["interactive_ready"]
            or isinstance(composer, herdr.NoComposer) or composer.text.strip()):
        raise Refusal(f"Wait until {place.pane} is idle and its input is empty.")


def _complete_opening(request: UnitLaunch, pane: str) -> None:
    if isinstance(request.source, UnitCast):
        saved = producer_creation.read_record(request.source.path)
        producer_creation.write_record(request.source.path, {**saved, "completed_pane": pane})
    request.opening.unlink(missing_ok=True)


def _finish_cast(request: UnitLaunchConfiguration, source: UnitCast) -> int:
    pane = producer_creation.read_record(source.path).get("completed_pane")
    if not isinstance(pane, str):
        raise Refusal(f"{request.unit_id}: the cast opening is not confirmed")
    assert isinstance(request.session, ResumedSession)
    request.opening.unlink(missing_ok=True)
    record(request)
    _clear_unit_intent(request.production, request.unit_id)
    source.close_source(pane)
    source.path.unlink()
    print(f"Unit {request.unit_id} under {request.production.name}, tab {request.unit_id}, pane {pane}")
    print(f"Same conversation {request.session.session_id}, folder {request.session_cwd}, worktree {request.worktree}")
    return 0


def _opening_home(fields: Mapping[str, str]) -> Path:
    home = pane_launch.config_home(fields)
    if isinstance(home, staff.SessionHome):
        return home.path
    from scripts.accounts import accounts

    print(f"anomaly: {fields['session_id']}: session home is unknown; select the normal account", file=sys.stderr)
    return accounts.role_account("unit").dir


def finish_opening(request: UnitLaunch, marked: LabeledSessionFound, *,
                   intent: member_launch.UnitLaunchIntent | member_launch.NoUnitLaunchIntent = member_launch.NO_UNIT_LAUNCH_INTENT
                   ) -> herdr.PromptSubmitOutcome | NoPendingOpening:
    """Finish the opening for this live session, without starting a second session."""

    pending = request.opening
    if not pending.exists():
        return NoPendingOpening()
    fields = cast(dict[str, str], json.loads(pending.read_text(encoding="utf-8")))
    claude = marked.unit.claude
    if not isinstance(claude, unit_lookup.LiveClaude) or claude.session_id != fields["session_id"]:
        observed = sessions.session_liveness(fields["session_id"])
        if isinstance(observed, sessions.SessionNotLive):
            pending.unlink()
            return NoPendingOpening()
        if isinstance(observed, sessions.SessionLivenessUnknown):
            raise Refusal(f"cannot tell whether pending session {fields['session_id']} runs: {observed.reason}")
        raise Refusal("pending opening does not name the session that carries the unit's session label")
    home = intent.home if isinstance(intent, member_launch.UnitLaunchIntent) else _opening_home(fields)
    transcript = herdr.SessionTranscript(home, fields["session_id"])
    at = datetime.fromisoformat(fields["launched_at"])
    publish_unit_director(request, transcript, saved_unit_type(fields), at, intent)
    outcome = (herdr.PromptSubmitted(datetime.fromisoformat(fields["prompt_confirmed_at"]))
               if isinstance(request.source, UnitCast) and "prompt_confirmed_at" in fields
               else herdr.submitted_prompt(transcript, fields["prompt"], at))
    if outcome.state != "confirmed":
        place = marked.unit.place
        retry = isinstance(request.source, UnitCast)
        if retry:
            _require_empty_input(place, codex=False)
        opening = herdr.OpeningPrompt(fields["prompt"], transcript, may_type=retry)
        outcome = herdr.Herdr(place.session).submit_opening_prompt(place.pane, opening, at, int(request.timeout * 1000))
    if outcome.state == "confirmed" and outcome.publication_error is None:
        _complete_opening(request, marked.unit.place.pane)
    return outcome


def recover_codex_unit(request: UnitLaunch, intent: member_launch.UnitLaunchIntent
                      ) -> herdr.PromptSubmitOutcome | NoPendingOpening:
    """Recover the same native pane or prove that no pending opening runs."""
    pending = request.opening
    fields = read_opening(pending)
    record = staff.authority_snapshot()
    owner = unit_profile_owner(request.production, request.unit_id, record, intent.intent_id)
    enrolled = record.by_id(staff.StaffId(owner.staff_id)) if isinstance(owner, models_registry.EnrolledProfileOwner) else None
    if enrolled is not None and _gives_row_to_start(request, enrolled):
        enrolled = None
    live = not development_roles.is_test_kind(_unit_admission_kind(request.production, request.unit_id, record))
    pane_gone = True
    identity = fields.get("session_id", "")
    if (enrolled is not None and not fields.get("pane")
            and identity == fields.get("resume") == enrolled.current_session):
        require_stopped_codex_unit(request.unit_id, enrolled)
        return NoPendingOpening()
    if fields.get("herdr_session") and fields.get("pane"):
        place = herdr.HerdrPlace(fields["herdr_session"], fields["pane"])
        client = herdr.Herdr(place.session)
        row = client.pane_row(place.pane)
        terminal = fields.get("terminal", "")
        saved = saved_first_turn(fields)
        marker = fields.get("launch_marker", "")
        if not terminal and not isinstance(row, pane_reader.NoPane) and (candidate := row.get("terminal_id")):
            if not isinstance(client.pane_activity(place.pane), herdr.PaneAtShell):
                observed = claimed_codex_process(client, place.pane, candidate, saved, marker)
                if observed is not None:
                    terminal = fields["terminal"] = candidate
                    write_text_atomic(pending, json.dumps(fields) + "\n")
        if terminal and (isinstance(row, pane_reader.NoPane) or row.get("terminal_id") != terminal):
            matches = [pane for pane in client.panes() if pane.get("terminal_id") == terminal]
            if len(matches) > 1:
                raise Refusal(f"{terminal}: the claimed terminal has more than one pane")
            if matches:
                row = matches[0]
                place = herdr.HerdrPlace(place.session, row["pane_id"])
                _ = fields.setdefault("original_pane", fields["pane"])
                fields["pane"] = place.pane
                write_text_atomic(pending, json.dumps(fields) + "\n")
            else:
                row = pane_reader.NoPane(place.pane)
        if not isinstance(row, pane_reader.NoPane) and terminal:
            if not isinstance(client.pane_activity(place.pane), herdr.PaneAtShell):
                return complete_claimed_codex_unit(request, intent, client, pending, fields)
        missing_pane_owner = enrolled if isinstance(row, pane_reader.NoPane) else None
        if missing_pane_owner is not None:
            require_stopped_codex_unit(request.unit_id, missing_pane_owner)
        require_no_codex_start_process(marker, saved)
        if missing_pane_owner is not None:
            return reopen_stopped_codex_claim(request, intent, pending, fields, missing_pane_owner)
        if not identity and (live or isinstance(row, pane_reader.NoPane) and saved is None and not marker):
            identity = fields.get("resume", "")
        pane_gone = isinstance(row, pane_reader.NoPane)
        if not identity:
            if not terminal and not isinstance(row, pane_reader.NoPane) and not isinstance(client.pane_activity(place.pane), herdr.PaneAtShell):
                inspect = inspect_codex_pane(client, place.pane, "the claimed terminal is unknown")
                clear = shlex.join(["rm", "--", str(pending)])
                raise Refusal(f"{inspect} Run {clear} after you confirm the original launch has stopped.")
            if saved is None and not marker and not isinstance(row, pane_reader.NoPane):
                raise Refusal(f"Run ps -u {os.getuid()} -o pid,lstart,args to inspect Codex processes. "
                              + f"After you confirm the saved launch has stopped, remove {shlex.quote(str(pending))}.")
            if not terminal or isinstance(row, pane_reader.NoPane):
                pending.unlink(missing_ok=True)
            return NoPendingOpening()
    if not identity and enrolled is not None:
        identity = enrolled.current_session
    if not identity:
        return NoPendingOpening()
    observed = herdr.read_conversation(identity, "codex")
    if isinstance(observed, herdr.UnknownConversation):
        raise Refusal(f"{identity}: {observed.reason}")
    if isinstance(observed, herdr.StoppedConversation):
        if isinstance(request.source, UnitCast) and enrolled is not None and fields:
            return reopen_stopped_codex_claim(request, intent, pending, fields, enrolled)
        receipt = None
        if fields.get("prompt_attempted") == "yes":
            transcript = herdr.SessionTranscript(intent.home, identity)
            receipt = codex_opening_receipt(transcript, fields["prompt"], datetime.fromisoformat(fields["launched_at"]))
            if isinstance(receipt, herdr.PromptNotSubmitted):
                return receipt
        if live and fields and (isinstance(request.session, NewSession) or request.session.session_id == identity):
            # The saved start made this conversation. Resume it in the claimed pane.
            _forget_start_process(fields, pane=pane_gone)
            if receipt is not None:
                fields["prompt_confirmed_at"] = receipt.at.isoformat()
            fields.update(session_id=identity, resume=identity)
            write_text_atomic(pending, json.dumps(fields) + "\n")
            return NoPendingOpening()
        if isinstance(request.session, ResumedSession) and request.session.session_id == identity:
            if receipt is not None:
                _forget_start_process(fields, pane=True)
                fields["resume"] = identity
                write_text_atomic(pending, json.dumps(fields) + "\n")
            else:
                pending.unlink(missing_ok=True)
            return NoPendingOpening()
        if isinstance(owner, models_registry.EnrolledProfileOwner):
            raise Refusal(f"{request.unit_id}: run agents restart --only {owner.staff_id} to start the retained session")
        if receipt is not None:
            pending.unlink(missing_ok=True)
            return receipt
        pending.unlink(missing_ok=True)
        return NoPendingOpening()
    if len(observed.pids) != 1:
        raise Refusal(f"{identity}: expected one Codex process")
    place = pane_reader.process_placement(observed.pids[0])
    if not isinstance(place, herdr.HerdrPlace):
        raise Refusal(f"{identity}: the Codex pane is unavailable")
    if live and not fields:
        # This start is complete. A later change of the role or the account does not apply to it.
        return herdr.PromptSubmitted(datetime.now(UTC))
    client = herdr.Herdr(place.session)
    process = None
    terminal = ""
    if fields:
        terminal = client.command_terminal(place.pane)
        process = claimed_codex_process(client, place.pane, terminal, saved_first_turn(fields), fields.get("launch_marker", ""))
        if process is None:
            raise inspect_codex_pane(client, place.pane, "the Codex process does not match the saved launch")
    pane = verify_codex_director(place, intent.home, request.session_cwd, intent.profile.settings)
    if pane.transcript.session_id != identity:
        raise Refusal(f"{identity}: the Codex pane has another session")
    if process is None:
        return herdr.PromptSubmitted(datetime.now(UTC))
    return finish_codex_unit_opening(request, intent, pane, pending, fields, terminal, process)


def saved_first_turn(fields: Mapping[str, str]) -> herdr.AgentProcessIdentity | None:
    if not (pid := fields.get("first_turn_pid")):
        return None
    start = fields.get("first_turn_start", "")
    if not pid.isdecimal() or int(pid) <= 0 or not start.isdecimal():
        raise Refusal("the saved Codex process identity is invalid")
    return herdr.AgentProcessIdentity(int(pid), int(start))


def inspect_codex_pane(client: herdr.Herdr, pane: str, reason: str) -> Refusal:
    command = shlex.join(client.argv("pane", "process-info", "--pane", pane))
    return Refusal(f"{pane}: {reason}. Run {command} to inspect the pane before retrying.")


def claimed_codex_process(client: herdr.Herdr, pane: str, terminal: str,
                          saved: herdr.AgentProcessIdentity | None, marker: str
                          ) -> herdr.AgentProcessIdentity | None:
    """Prove the foreground process belongs to the saved launch."""
    try:
        process = client.pane_agent_process(pane, terminal)
        if not isinstance(process.start_ticks, int) or (saved is not None and process != saved):
            return None
        if marker:
            if not herdr.codex_has_launch_marker(pane_record.process_arguments(process.pid), marker):
                return None
            return process if client.pane_agent_process(pane, terminal) == process else None
        return process if saved is not None else None
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
        return None


def stop_first_turn(process: herdr.AgentProcessIdentity, reason: str) -> str:
    if isinstance(process.start_ticks, herdr.ProcessGenerationUnavailable):
        return f"pid {process.pid}: {reason}. Run ps -p {process.pid} to inspect the process before stopping it."
    check = ("import os, signal; from scripts.herdr.herdr import AgentProcessIdentity, check_target; "
             f"p = AgentProcessIdentity({process.pid}, {process.start_ticks}); "
             'check_target(p, action="signal") and os.kill(p.pid, signal.SIGTERM)')
    command = shlex.join([str(SCRIPTS / "lib/py"), "-c", check])
    return f"pid {process.pid}: {reason}. Run {command} to stop the saved process."


def complete_claimed_codex_unit(request: UnitLaunch, intent: member_launch.UnitLaunchIntent,
                                client: herdr.Herdr, pending: Path, fields: dict[str, str]
                                ) -> herdr.PromptSubmitOutcome:
    """Prove the claimed Codex process before sending the unit opening."""
    pane, process = complete_codex_first_turn(client, fields, intent.home, request.session_cwd, intent.profile.settings,
                                               request.timeout, host_session_name(request), pending)
    return finish_codex_unit_opening(request, intent, pane, pending, fields, fields["terminal"], process)


def complete_codex_first_turn(client: herdr.Herdr, fields: dict[str, str], home: Path, folder: Path,
                              settings: models_registry.LaunchSettings, timeout: float, name: str,
                              pending: Path | None = None) -> tuple[VerifiedCodexLaunch, herdr.AgentProcessIdentity]:
    """Wait for the claimed process to report its conversation before the opening."""
    from scripts.herdr import worker_panes

    pane_id, terminal = fields["pane"], fields["terminal"]
    place = herdr.HerdrPlace(client.session, pane_id)
    original_pane = fields.get("original_pane")
    moved_from = herdr.ExistingPane(original_pane, terminal) if original_pane and original_pane != pane_id else None
    saved = saved_first_turn(fields)
    startup = fields.get("first_turn_prompt", "")
    marker = fields.get("launch_marker", "")

    def verify() -> VerifiedCodexLaunch:
        try:
            if moved_from is not None:
                return verify_codex_director(place, home, folder, settings, moved_from=moved_from)
            return verify_codex_director(place, home, folder, settings)
        except (pane_reader.CodexPaneStarting, pane_reader.CodexSessionPending):
            raise
        except (Refusal, OSError, ValueError, herdr_types.HerdrFailure) as error:
            observed = claimed_codex_process(client, pane_id, terminal, saved, marker)
            if observed is not None:
                raise Refusal(stop_first_turn(observed, str(error))) from error
            raise inspect_codex_pane(client, pane_id, str(error)) from error

    try:
        pane = verify()
    except pane_reader.CodexPaneStarting as error:
        if fields.get("session_id") or fields.get("resume"):
            raise Refusal(error.reason) from error
        first_pid = error.state.pid
        starting_reason = error.reason
        pane = None
    except pane_reader.CodexSessionPending as error:
        raise Refusal(str(error)) from error
    else:
        first_pid = pane.launch.get("pid")
        starting_reason = ""
    if pending is None and pane is not None and (not startup or pane.arguments[-2:] != ["--", startup]):
        return pane, client.pane_agent_process(pane_id, terminal)
    claimed = claimed_codex_process(client, pane_id, terminal, saved, marker)
    if claimed is None or claimed.pid != first_pid:
        if pending is None and starting_reason:
            raise Refusal(starting_reason)
        raise inspect_codex_pane(client, pane_id, "the Codex process does not match the saved launch")
    startup_arguments = ["--", startup] if startup else []
    started_with_prompt = pane is not None and bool(startup_arguments) and pane.arguments[-2:] == startup_arguments
    if not fields.get("session_id") and (pane is None or started_with_prompt or saved is not None):
        process = client.pane_agent_process(pane_id, terminal)
        if process != claimed or not isinstance(process.start_ticks, int):
            raise inspect_codex_pane(client, pane_id, "the first Codex process is unproved")
        fields["first_turn_pid"] = str(process.pid)
        fields["first_turn_start"] = str(process.start_ticks)
        if pending is not None:
            write_text_atomic(pending, json.dumps(fields) + "\n")
        if pane is None and (not startup_arguments or pane_record.process_arguments(process.pid)[-2:] != startup_arguments):
            raise Refusal(stop_first_turn(process, "the launch did not include the first prompt"))
        seconds = min(timeout, conf.read("direct").number("worker_first_turn_seconds"))
        try:
            native = worker_panes.wait_first_turn(client, pane_id, time.monotonic() + seconds,
                                                  session=pane.transcript.session_id if pane is not None else "")
        except (herdr_types.HerdrFailure, TimeoutError, subprocess.TimeoutExpired) as error:
            raise Refusal(stop_first_turn(process, str(error))) from error
        pane = verify()
        if (pane.launch.get("pid") != process.pid or pane.transcript.session_id != native
                or client.pane_agent_process(pane_id, terminal) != process):
            raise Refusal(f"{pane_id}: the Codex process changed after its first turn")
        if pending is not None:
            pane_record.write(client.session, {**pane.launch, "name": name})
    assert pane is not None
    process = client.pane_agent_process(pane_id, terminal)
    if process.pid != pane.launch.get("pid") or process != claimed:
        raise inspect_codex_pane(client, pane_id, "the Codex process changed")
    return pane, process


def finish_codex_unit_opening(request: UnitLaunch, intent: member_launch.UnitLaunchIntent,
                              pane: VerifiedCodexLaunch, pending: Path, fields: dict[str, str],
                              terminal: str, process: herdr.AgentProcessIdentity) -> herdr.PromptSubmitOutcome:
    client = herdr.Herdr(pane.place.session)
    started = pane.launch.get("proc_start", "")
    if not isinstance(process.start_ticks, int) or process.pid != pane.launch.get("pid") or not started:
        raise inspect_codex_pane(client, pane.place.pane, "the Codex process generation is unproved")

    def check_process() -> None:
        try:
            current = client.pane_agent_process(pane.place.pane, terminal)
            native = pane_reader.native_process(process.pid, "codex")
        except (herdr_types.HerdrFailure, OSError, ValueError) as error:
            raise staff.StaffRefused(str(inspect_codex_pane(client, pane.place.pane, str(error)))) from error
        if current != process or native.started != started or native.current_identity != pane.transcript.session_id:
            reason = "the Codex process changed before publication"
            raise staff.StaffRefused(str(inspect_codex_pane(client, pane.place.pane, reason)))

    expected = fields.get("session_id") or fields.get("resume")
    if claimed_codex_process(client, pane.place.pane, terminal, saved_first_turn(fields),
                             fields.get("launch_marker", "")) != process:
        raise inspect_codex_pane(client, pane.place.pane, "the Codex process does not match the saved launch")
    if expected and pane.transcript.session_id != expected:
        raise Refusal(f"{expected}: the Codex pane has another session")
    if not expected:
        fields["prompt"] = codex_unit_opening_prompt(fields)
    fields["session_id"] = pane.transcript.session_id
    fields["pane"] = pane.place.pane
    fields["terminal"] = terminal
    fields["first_turn_pid"] = str(process.pid)
    fields["first_turn_start"] = str(process.start_ticks)
    write_text_atomic(pending, json.dumps(fields) + "\n")
    at = datetime.fromisoformat(fields["launched_at"])
    unit_process = staff.UnitProcess(process.pid, process.start_ticks,
                                     local_probe=lambda: herdr.local_process_generation_matches(process))
    publish_unit_director(request, pane.transcript, saved_unit_type(fields), at, intent,
                          check_process=check_process, unit_process=unit_process)
    if confirmed := fields.get("prompt_confirmed_at"):
        _complete_opening(request, pane.place.pane)
        return herdr.PromptSubmitted(datetime.fromisoformat(confirmed))

    def remember_attempt() -> None:
        fields["prompt_attempted"] = "yes"
        write_text_atomic(pending, json.dumps(fields) + "\n")

    retry = isinstance(request.source, UnitCast) and bool(request.source.saved)
    if retry and isinstance(receipt := codex_opening_receipt(pane.transcript, fields["prompt"], at), herdr.PromptSubmitted):
        _complete_opening(request, pane.place.pane)
        return receipt
    if retry:
        _require_empty_input(pane.place, codex=True)
    may_type = retry or fields.get("prompt_attempted") != "yes"
    recipient = herdr.ClaimedPromptRecipient(terminal, herdr.PromptRecipientProcess(process.pid, started), process)
    try:
        outcome = submit_codex_director(pane, fields["prompt"], at, int(request.timeout * 1000), may_type=may_type,
                                        claimed_recipient=recipient, before_type=remember_attempt)
    except (TimeoutError, subprocess.TimeoutExpired) as error:
        raise Refusal(stop_first_turn(process, str(error))) from error
    if isinstance(outcome, herdr.PromptSubmitted) and outcome.publication_error is None:
        _complete_opening(request, pane.place.pane)
    elif isinstance(outcome, herdr.PromptNotSubmitted):
        if may_type and outcome.state == "not_sent" and fields.pop("prompt_attempted", None):
            write_text_atomic(pending, json.dumps(fields) + "\n")
        attach = shlex.join(["herdr", "session", "attach", pane.place.session])
        outcome = replace(outcome, reason=f"{outcome.reason}. Run {attach} to inspect pane {pane.place.pane}.")
    return outcome


def close_unsent_session(request: UnitLaunch, outcome: herdr.PromptSubmitOutcome) -> str:
    """Close a new session that never got its prompt, so no half-started unit stays behind.

    The staff row, .unit.toml and worktree stay: the same command finds them and starts the session
    again. A prompt typed even once may have started work, so that session stays open.
    """

    if outcome.state != "not_sent":
        return ""
    found = launched_unit(request)
    if isinstance(found, NoLabeledSession):
        return "; run the same command again"
    try:
        herdr.close_agent(found.unit.place.session, found.unit.place.pane)
    except herdr_types.HerdrFailure as error:
        return f"; its session {found.unit.place.session} could not be closed: {error}"
    return "; its session is closed: run the same command again"


class NoOpeningRecord(NamedTuple):
    """This unit has no saved opening to reconcile."""


class DeadPendingOpening(NamedTuple):
    """The saved opening's native session is confirmed stopped."""

    record: Path


class LivePendingOpening(NamedTuple):
    """The saved opening's native session has a running process."""

    session_id: str
    process: sessions.LiveSessionProcess


def _pending_launch(request: UnitLaunch | RequestedUnitLaunch) -> NoOpeningRecord | DeadPendingOpening | LivePendingOpening:
    return _observe_opening(request.opening)


def _observe_opening(pending: Path) -> NoOpeningRecord | DeadPendingOpening | LivePendingOpening:
    """Observe pending launch liveness without changing its recovery evidence."""
    if not pending.exists():
        return NoOpeningRecord()
    fields = cast(dict[str, str], json.loads(pending.read_text(encoding="utf-8")))
    native = str(staff.native_id(fields["session_id"]))
    live = sessions.session_liveness(native)
    if isinstance(live, sessions.SessionLivenessUnknown):
        raise Refusal(f"cannot locate pending session {native}: {live.reason}")
    if isinstance(live, sessions.LiveSessionProcess):
        return LivePendingOpening(native, live)
    return DeadPendingOpening(pending)


def launched_unit(request: UnitLaunch | RequestedUnitLaunch) -> LabeledSessionFound | NoLabeledSession:
    """Find the unit session through its pending opening or native runtime identity."""

    name = request.unit if isinstance(request, RequestedUnitLaunch) else request.identity.unit
    pending = _pending_launch(request)
    if isinstance(pending, LivePendingOpening):
        native = pending.session_id
        place = pane_reader.process_placement(pending.process.pid)
        if isinstance(place, pane_reader.UnprovedHerdrPlacement):
            raise Refusal(place.reason)
        if isinstance(place, pane_reader.NotInHerdr):
            raise Refusal(f"pending session {native} runs outside herdr")
        observed = herdr.Herdr(place.session).native_session(place.pane, "claude", request.timeout)
        if observed != native:
            raise Refusal(f"pending session {native} differs from pane identity {observed}")
        return LabeledSessionFound(unit_lookup.LabeledSession(name,
            unit_lookup.LiveClaude(name, native, "", pending.process.pid), place, identity=unit_lookup.LiveSession(native)))
    try:
        pane = unit_lookup.labeled_session(request.production.name, name)
    except OSError as error:
        raise Refusal(f"cannot tell whether Claude runs for {name}: {error}") from error
    return NoLabeledSession() if pane is None else LabeledSessionFound(pane)


def registry_remote_control(claude: unit_lookup.Claude) -> bool:
    """Remote Control is on when this session's registry record carries a bridge session.

    The record does not scroll off, as the pane's "/remote-control is active" line does
    once the opening prompt starts work.
    """
    from scripts.message import sessions

    if not isinstance(claude, unit_lookup.LiveClaude):
        return False
    record = sessions.read_session(sessions.sessions_dir() / f"{claude.pid}.json")
    if isinstance(record, sessions.UnreadableSessionRecord) or record["sessionId"] != claude.session_id:
        return False
    return sessions.remote_control(record) == "active"


def wait_for_remote_control(request: UnitLaunch) -> unit_lookup.LabeledSession:
    found = launched_unit(request)
    if isinstance(found, NoLabeledSession):
        raise RuntimeError(f"{request.identity.unit}: no session has its native runtime identity")
    launched = found.unit
    deadline = time.monotonic() + request.timeout
    while True:
        if not isinstance(launched.claude, unit_lookup.LiveClaude):
            # Read the session again until its native identity has a live Claude.
            try:
                again = launched_unit(request)
            except OSError:
                again = found
            if isinstance(again, LabeledSessionFound):
                launched = again.unit
        if registry_remote_control(launched.claude):
            return launched
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(f"anomaly: {request.identity.unit}: registry has no remote-control evidence", file=sys.stderr)
            raise RuntimeError(f"{request.identity.unit} (herdr {launched.place.session}:{launched.place.pane}): /remote-control did not become active")
        time.sleep(min(0.5, remaining))


def record(request: UnitLaunchConfiguration) -> None:
    production = request.production
    log_line = f"added {request.unit_id} ({request.mode_name}), worktree {request.worktree}"
    if production.log.exists() and any(log_line in line for line in production.log.read_text(encoding="utf-8").splitlines()):
        return
    stamp = datetime.now(production.zone).strftime("%H:%M %Z")
    _ = production_log.append_lines(production.log, (f"- {stamp}: {log_line}",))


def account_for_launch(request: RequestedUnitLaunch, target: str = "", config_dir: str = "",
                       *, source_fallback: bool = False, test_role: bool | None = None) -> ClaudeLaunchAccount:
    """Use the units account unless rollback requires the proved source account."""
    from scripts.accounts import accounts
    try:
        if source_fallback and isinstance(request.session, ResumedSession) and not config_dir:
            from scripts.production import unit_move

            try:
                conversation = unit_move.unit_conversation(None, session_id=request.session.session_id)
            except staff.StaffUnreadable:
                raise
            except (OSError, unit_move.RenameRefused):
                conversation = unit_move.NoUnitConversation()
            if not isinstance(conversation, unit_move.UnitConversation) or conversation.account != target:
                raise Refusal("--source-fallback must name the pane launch's source account")
            _ = accounts.prepare_claude_launch(conversation.account, resume=True)
            return accounts.NamedAccount(conversation.account, accounts.claude_account_dir(conversation.account))
        elif source_fallback:
            raise Refusal("--source-fallback requires a resumed session and its pane launch account")
        if test_role is None:
            native = request.session.session_id if isinstance(request.session, ResumedSession) else ""
            test_role = development_roles.is_test_kind(
                _unit_admission_kind(request.production, request.unit_id, staff.initial_snapshot(), native))
        if test_role:
            return accounts.account_for_group_launch("unit", resume=isinstance(request.session, ResumedSession),
                                                     target=target, config_dir=config_dir, test_role=True)
        return accounts.account_for_group_launch("unit", resume=isinstance(request.session, ResumedSession),
                                                 target=target, config_dir=config_dir, source_fallback=source_fallback)
    except accounts.AccountsError as error:
        raise Refusal(str(error)) from error


def transcript_model(session_id: str) -> str:
    """Read the model of the latest real assistant turn."""
    turn = pane_record.claude_turn_settings(session_id)
    return turn.model if isinstance(turn, pane_record.ClaudeTurnSettings) else ""


def model_for_resume(request: RequestedUnitLaunch, explicit: str = "") -> str:
    """Read the configured model for a unit resume."""
    if isinstance(request.session, NewSession):
        if explicit:
            raise Refusal("--model requires --resume")
        return ""
    return models_registry.launch_settings("production", "director", "claude",
                                            configuration=models_registry.current_launch_snapshot()).model


def autocompact_for_resume(request: RequestedUnitLaunch, explicit: str = "") -> str:
    """The session's recorded auto-compact window, with --autocompact as the value to record."""
    if isinstance(request.session, NewSession):
        if explicit:
            raise Refusal("--autocompact requires --resume")
        return ""
    try:
        if explicit:
            value = autocompact.checked(explicit)
            return "" if value == autocompact.AUTO else value
        return autocompact.recorded(request.session.session_id)
    except (autocompact.BadAutocompact, OSError, UnicodeError) as error:
        raise Refusal(f"auto-compact record: {error}") from error


def registered_unit(request: RequestedUnitLaunch, record: staff.StaffSnapshot) -> bool:
    """Require complete admission before a resume can change only its settings."""
    if not isinstance(request.session, ResumedSession):
        return False
    found = checked_unit_member(request.production, request.unit, record,
                                identity=session_staff.LiveSession(request.session.session_id),
                                allow_namesakes=request.allow_namesakes)
    if not isinstance(found, staff_sources.MemberFound) or not isinstance(found.row.worktree, staff.PresentWorktree):
        return False
    worktree = unit_lookup.local_worktree(found).path
    return isinstance(unit_config.read(worktree, cleanup=False), unit_config.UnitConfig)


def set_autocompact(request: RequestedUnitLaunch, session_id: str, value: str) -> None:
    """Record a registered unit's window for its next restart; a running unit is not relaunched."""
    try:
        value = autocompact.checked(value)
        autocompact.record(session_id, value)
    except (autocompact.BadAutocompact, OSError, UnicodeError) as error:
        raise Refusal(f"auto-compact record: {error}") from error
    setting = "the saved setting" if value == autocompact.AUTO else f"auto-compact {value}"
    print(f"{request.unit}: {setting} applies to session {session_id} at its next restart")


def configuration_for(request: UnitLaunch) -> unit_config.UnitConfig:
    """Keep saved responsibilities or use explicit launch responsibilities."""
    existing = unit_config.read(request.worktree, cleanup=False)
    if isinstance(request.session, ResumedSession) and isinstance(existing, unit_config.UnitConfig):
        selected = (unit_config.parse_port_cell(request.port.value)
                    if isinstance(existing.port, unit_config.NoAppPort) and isinstance(request.port, SuppliedCell)
                    else existing.port)
        return replace(existing, port=unit_config.default_port(request.production.checkout, selected))
    plan = (unit_config.PlanFile(request.plan_path) if not isinstance(request.plan, Standby) else
            unit_config.PermanentPlan() if request.plan.permanent else unit_config.StandbyPlan())
    try:
        selected = (unit_config.parse_port_cell(request.port.value) if isinstance(request.port, SuppliedCell)
                    else existing.port if isinstance(existing, unit_config.UnitConfig) else unit_config.NoAppPort())
        port = unit_config.default_port(request.production.checkout, selected)
    except unit_config.ConfigRefused as error:
        raise Refusal(f"unit {request.unit_id}: {error}") from error
    responsibilities = (existing.responsibilities if isinstance(existing, unit_config.UnitConfig) else
                        tuple(dict.fromkeys(request.responsibilities)))
    config = unit_config.UnitConfig(plan, port, responsibilities)
    if isinstance(existing, unit_config.UnitConfig):
        comparable = replace(existing, port=port) if isinstance(existing.port, unit_config.NoAppPort) else existing
        stub = stub_plan(request.production, request.identity.unit)
        if (isinstance(request.plan, PlanGiven) and existing.plan == unit_config.PlanFile(stub)
                and recorded_mode(request, stub.as_posix()) == "brief"):
            comparable = replace(comparable, plan=plan)
        key = unit_config.first_difference(comparable, config)
        if key:
            raise Refusal(f"{request.worktree / '.unit.toml'}: {key} differs; no file was changed")
    elif (request.worktree / ".unit.toml").exists() or (request.worktree / ".unit.toml").is_symlink():
        raise Refusal(existing.reason)
    return config


@dataclass(frozen=True)
class UnitAdmissionPending:
    """Repository admission is ready; the backend has not published native membership."""


@dataclass(frozen=True)
class UnitMembershipPublished:
    """An observed native backend has durable unit membership."""

    row: staff.StaffRow


def admit_unit(request: UnitLaunch, *,
               record: staff.StaffSnapshot | None = None) -> UnitAdmissionPending | UnitMembershipPublished:
    """Create the actual worktree before the row, then publish the checked config."""
    staff.validate_unit_name_for_write(request.unit_id)
    record = staff.initial_snapshot() if record is None else record
    selected = checked_unit_member(request.production, request.unit_id, record,
                                   identity=(session_staff.LiveSession(request.session.session_id)
                                             if isinstance(request.session, ResumedSession) else session_staff.NO_SESSION),
                                   allow_namesakes=request.allow_namesakes)
    config = configuration_for(request)
    ensure_worktree(request)
    location = staff.PresentWorktree(remote.local_machine(), request.worktree.resolve())
    git_exclude.require_untracked_ignored(request.worktree, ".unit.toml", planned_pattern="/.unit.toml")
    row = selected.row if isinstance(selected, staff_sources.MemberFound) else None
    if row is not None:
        row = ensure_staff_unit(request.production, request.unit_id, worktree=location, record=record,
                                runtime_id=request.session.session_id if isinstance(request.session, ResumedSession) else "",
                                unit_type=request.unit_type, allow_namesakes=request.allow_namesakes)
    _ = unit_config.write(request.worktree, config)
    return UnitMembershipPublished(row) if row is not None else UnitAdmissionPending()


def admission_names(request: UnitLaunchConfiguration, record: staff.StaffSnapshot, *, preflight: bool = False,
                    ) -> tuple[build_folders.PublicationName, ...]:
    try:
        word = build_folders.repo_word(request.production.checkout)
    except (OSError, ValueError):
        if not preflight:
            raise
        return build_folders.checkout_publication_names(request.worktree)
    output = worktrees.unit_checkout_output(request.worktree, word, request.unit_id)
    if not preflight:
        try:
            repo = worktrees.main_checkout(request.production.checkout)
            worktrees.check_output_repository(repo, output, root=build_folders.build_root())
        except worktrees.UnknownRepoWord as error:
            raise Refusal(str(error)) from error
    member = checked_unit_member(request.production, request.unit_id, record,
                                 identity=(session_staff.LiveSession(request.session.session_id)
                                           if isinstance(request.session, ResumedSession) else session_staff.NO_SESSION),
                                 allow_namesakes=request.allow_namesakes)
    old = (build_folders.checkout_publication_names(member.row.worktree.path)
           if isinstance(member, staff_sources.MemberFound)
           and isinstance(member.row.worktree, (staff.PresentWorktree, staff.RemovedWorktree)) else ())
    return tuple(dict.fromkeys((*old, *worktrees.checkout_publication_names(request.worktree, output))))


def confirm_admission(request: UnitLaunch, reservation: build_folders.PublicationReservation) -> None:
    record = staff.authority_snapshot()
    if record.completeness is staff.StaffCompleteness.INCOMPLETE:
        raise staff.StaffUnreadable("the staff authority snapshot is incomplete")
    member = checked_unit_member(request.production, request.unit_id, record, allow_namesakes=request.allow_namesakes)
    if (isinstance(member, staff_sources.MemberFound)
            and member.row.worktree == staff.PresentWorktree(remote.local_machine(), request.worktree.resolve())):
        build_folders.settle_publication(reservation)


def reserve_admission(request: UnitLaunch, record: staff.StaffSnapshot,
                      scope: ExitStack) -> build_folders.PublicationReservation | None:
    names = admission_names(request, record)
    _ = scope.enter_context(build_folders.hold_publication_names(names))
    destination = next((name for name in names if name.path == request.worktree), None)
    if destination is None:
        return None
    purpose = f"admit unit {request.production.checkout}/{request.unit_id} at {request.worktree}"
    reservation = build_folders.reserve_publication(uuid4(), purpose, names, destination)
    _ = scope.enter_context(build_folders.resume_publication(reservation))
    return reservation


def _recover_admission_base(request: UnitLaunch, pending: Path) -> None:
    """Match the old base to the admission commit for this production and unit."""
    legacy = pending.parent.parent / pending.name
    if pending.exists() or not legacy.is_file() or not request.worktree.is_dir():
        return
    base = legacy.read_text(encoding="utf-8").strip()
    if not base or base != git(request.production, "-C", str(request.worktree), "rev-parse", "HEAD").stdout.strip():
        return
    tip = git(request.production, "rev-parse", request.production.merge_branch).stdout.strip()
    unit = f": add unit {request.unit_id} ("
    subjects = git(request.production, "log", "--first-parent", "--format=%s", "--fixed-strings",
                   f"--grep={unit}", f"{base}..{tip}").stdout.splitlines()
    if subjects != [f"production({request.production.name}){unit}{request.mode_name})"]:
        return
    pending.parent.mkdir(parents=True, exist_ok=True)
    _ = legacy.rename(pending)


def publish_unit(ready: ReadyToLaunch, *,
                 record: staff.StaffSnapshot | None = None) -> UnitAdmissionPending | UnitMembershipPublished:
    """Admit the actual worktree before committing its stub plan."""
    request = ready.launch
    ref = admission_ref(request.production)
    before = git(request.production, "rev-parse", ref).stdout.strip()
    pending = _unit_state_folder(request.production, "add-unit-admissions", request.unit_kind) / f"{request.unit_id}.base"
    publication = admit_unit(request, record=record)
    if (not pending.exists()
            and (isinstance(ready.row, NoUnitRow) or isinstance(ready.plan_transition, BriefToPlanTransition))
            and git(request.production, "-C", str(request.worktree), "rev-parse", "HEAD").stdout.strip() == before):
        write_text_atomic(pending, before + "\n")
    write_stub(request)
    if isinstance(ready.plan_transition, BriefToPlanTransition):
        brief = _unit_member(request.production, request.unit_id, staff.initial_snapshot(), "")
        if brief is not None:
            write_text_atomic(_replaced_brief_record(request), brief.current_session + "\n")
    commit_unit(request, ready.plan_transition)
    # A retry can create the first commit that identifies the owner of the old base.
    if request.unit_kind is not None and development_roles.is_test_kind(request.unit_kind):
        _recover_admission_base(request, pending)
    # Keep the original base until the worktree includes its admission commit.
    if pending.exists():
        base = pending.read_text(encoding="utf-8").strip()
        target = git(request.production, "rev-parse", ref).stdout.strip()
        head = git(request.production, "-C", str(request.worktree), "rev-parse", "HEAD").stdout.strip()
        if head == base:
            _ = git(request.production, "-C", str(request.worktree), "merge", "--ff-only", target)
        elif git(request.production, "merge-base", "--is-ancestor", target, head, check=False).returncode:
            raise Refusal(f"unit {request.unit_id}: unfinished admission worktree moved from {base}; no launch was started")
        pending.unlink()
    return publication


def checked_unit_member(production: Production, unit: str,
                        record: staff.StaffSnapshot, *,
                        identity: session_staff.LiveSession | session_staff.NoSession = session_staff.NO_SESSION,
                        allow_namesakes: bool = False,
                        ) -> staff_sources.MemberFound | staff_sources.NoSuchMember:
    """Validate existing ownership before admission makes any repository change."""
    selector = staff_sources.UnitMember(production.name, unit)
    rows = record.find(kind=_unit_admission_kind(production, unit, record))
    if isinstance(identity, session_staff.LiveSession):
        found = staff_sources.member(staff_sources.ObservedUnit(unit, identity), record)
    else:
        # A new admission checks reserved names in staff, without observing a process.
        for row in rows:
            if (row.parent == staff.ReportsTo(production.owner.id) and row.name != unit
                    and unit_names.stem(row.name) == unit_names.stem(unit)):
                raise Refusal(f"unit {unit} conflicts with the existing name {row.name}")
        reservations = [row.id for row in rows if row.name == unit_names.name(unit)
                        and (not allow_namesakes or row.parent == staff.ReportsTo(production.owner.id))]
        if len(reservations) > 1:
            raise staff.StaffUnreadable(f"{unit}: no unique staff entry")
        row = record.by_id(reservations[0]) if reservations else None
        found = staff_sources.MemberFound(row) if row is not None else staff_sources.NoSuchMember(selector)
    if isinstance(found, staff_sources.NoSuchMember):
        if (isinstance(identity, session_staff.LiveSession)
                and any(row.name == unit_names.name(unit)
                        and (not allow_namesakes or row.parent == staff.ReportsTo(production.owner.id))
                        for row in rows)):
            raise Refusal(f"{unit}: native session conflicts with retained staff identity")
        try:
            staff.require_available_name(unit_names.name(unit), record.all_rows)
        except staff.StaffRefused as error:
            raise Refusal(str(error)) from error
    if isinstance(found, staff_sources.MemberFound):
        if isinstance(found.row.worktree, staff.RemovedWorktree):
            raise Refusal(f"unit {unit} has a removed worktree. Use agents retire {found.row.id} to free the name.")
        if found.row.parent != staff.ReportsTo(production.owner.id):
            owner = record.by_id(found.row.parent.id) if isinstance(found.row.parent, staff.ReportsTo) else None
            if owner is None or development_roles.base_kind(owner.kind) != "showrunner":
                raise staff.StaffUnreadable(f"{found.row.name}: no showrunner staff row")
            raise Refusal(f"{found.row.name} is under {owner.name}; to move it, run: "
                          + f"staff.py move {owner.name}/{found.row.name} {production.name}")
    return found


def ensure_staff_unit(production: Production, unit: str, *,
                      worktree: staff.PresentWorktree | staff.WorktreeUnfilled = staff.WORKTREE_UNFILLED,
                      runtime_id: str = "",
                      record: staff.StaffSnapshot | None = None,
                      unit_type: staff.UnitType | None = None,
                      allow_namesakes: bool = False,
                      unit_process: staff.UnitProcess | None = None) -> staff.StaffRow:
    """Admit a unit with its location."""
    record = staff.initial_snapshot() if record is None else record
    found = checked_unit_member(production, unit, record,
                                identity=session_staff.LiveSession(runtime_id) if runtime_id else session_staff.NO_SESSION,
                                allow_namesakes=allow_namesakes)
    if isinstance(found, staff_sources.MemberFound):
        if unit_type is not None and staff.UnitDetails(unit_type) != found.row.unit_type:
            raise Refusal(f"unit {unit}: explicit unit_type conflicts with staff")
        if runtime_id and found.row.current_session != staff.native_id(runtime_id):
            raise Refusal(f"{unit}: native session conflicts with retained staff identity")
        if isinstance(worktree, staff.WorktreeUnfilled) or worktree == found.row.worktree:
            return pane_launch.staff_admitted(found.row)
        return pane_launch.staff_admitted(staff.set_worktree(found.row.id, worktree,
                                         expected=found.row.worktree, unit_process=unit_process))
    if isinstance(worktree, staff.WorktreeUnfilled):
        raise Refusal(f"unit {unit}: no filled worktree for admission")
    staff.validate_unit_name_for_write(unit)
    runner = ensure_staff_showrunner(production)
    kind = _unit_admission_kind(production, unit, record, runtime_id)
    return pane_launch.staff_admitted(staff.ensure(kind, name=unit_names.name(unit), parent=staff.ReportsTo(runner.id),
                                                  worktree=worktree, runtime_id=runtime_id, unit_type=unit_type,
                                                  unit_process=unit_process))


def _retry_without_profile(argv: list[str]) -> str:
    arguments = iter(argv)
    retry = [str(SCRIPTS / "lib/py"), str(Path(__file__).resolve())]
    for argument in arguments:
        if argument == "--":
            retry.extend((argument, *arguments))
            break
        option, equals, _value = argument.partition("=")
        if option.startswith("--prof") and "--profile".startswith(option):
            if not equals:
                _ = next(arguments)
        else:
            retry.append(argument)
    return shlex.join(retry)


def _retry_command(script: Path, argv: list[str]) -> str:
    return shlex.join([str(SCRIPTS / "lib/py"), str(script.resolve()), *argv])


def publication_refusal(script: Path, argv: list[str], error: main_publish.Refusal) -> Refusal:
    retry = _retry_command(script, argv)
    detail = " ".join(str(error).splitlines())
    return Refusal(f"Cannot publish to origin/main: {detail}. Run {retry} to retry.")


def _main(argv: list[str], source_cast: LaunchSource = ORDINARY_LAUNCH) -> int:
    preview = isinstance(source_cast, UnitCast) and source_cast.dry_run

    def publish(ready: ReadyToLaunch, record: staff.StaffSnapshot) -> None:
        try:
            _ = publish_unit(ready, record=record)
        except main_publish.Refusal as error:
            if isinstance(source_cast, UnitCast):
                raise Refusal(str(error)) from error
            retry = argv
            if isinstance(handoff, StoppedSessionHandoff):
                retry = ["--resume" if arg == "--attach" else
                         f"--resume={handoff.session_id}" if arg == f"--attach={handoff.session_id}" else arg
                         for arg in argv]
            raise publication_refusal(Path(__file__), retry, error) from error

    parser = argparse.ArgumentParser()
    _ = parser.add_argument("--production", required=True)
    _ = parser.add_argument("--unit-type", choices=staff.UNIT_TYPES)
    _ = parser.add_argument("name")
    _ = parser.add_argument("remit", nargs="?",
                            help="a plan path (no space, with a slash or .md) or brief words; none uses the unit record")
    _ = parser.add_argument("--plan", type=Path, help=argparse.SUPPRESS)
    _ = parser.add_argument("--port", type=int)
    _ = parser.add_argument("--responsibility", action="append", default=[], metavar="NAME")
    _ = parser.add_argument("--timeout", type=float, default=90.0)
    conversation = parser.add_mutually_exclusive_group()
    _ = conversation.add_argument("--resume")
    _ = conversation.add_argument("--attach", help="safely stop a running session and resume it as this unit")
    _ = parser.add_argument("--account", default="")
    _ = parser.add_argument("--profile", default="", metavar="FAMILY:MODEL:EFFORT")
    _ = parser.add_argument("--drop-launch-intent", action="store_true",
                            help="clear a failed unit launch intent and exit")
    _ = parser.add_argument("--source-fallback", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--model", default="")
    _ = parser.add_argument("--autocompact", default="", help="auto or 100k-1M; kept for every relaunch of --resume; a listed unit only records it")
    _ = parser.add_argument("--config-dir", default="", help=argparse.SUPPRESS)
    _ = parser.add_argument("--cwd")
    _ = parser.add_argument("--code-mode", action="store_true",
                            help="start in Code Mode with Remote Control; each restart keeps both")
    args = parser.parse_args(argv)
    casting = isinstance(source_cast, UnitCast)
    explicit_plan = cast(Path | None, args.plan)
    if explicit_plan is not None:
        if cast(str | None, args.remit) is not None:
            parser.error("give a plan or a positional remit")
        args.remit = explicit_plan
    unit = cast(str, args.name)
    staff.validate_unit_name_for_write(unit)
    try:
        from scripts.accounts import moves

        initial = staff.initial_snapshot()
        production = read_production(cast(str, args.production), record=initial)
        native = cast(str | None, args.resume) or cast(str | None, args.attach) or ""
        test_role = development_roles.is_test_kind(_unit_admission_kind(production, unit, initial, native))
        candidate = cast(str, args.profile)
        drop_intent = cast(bool, args.drop_launch_intent)
        if not test_role and candidate:
            live_parent = not development_roles.is_test_kind(production.owner.kind)
            reason = (f"The production {production.owner.name} is live." if live_parent
                      else f"The staff record classifies {unit} as a live unit.")
            raise Refusal(f"{reason} Run {_retry_without_profile(argv)}.")
        if candidate and (cast(str | None, args.resume) is not None or cast(str | None, args.attach) is not None):
            raise Refusal("--profile requires a new unit")
        claim = sha256(unit.encode()).hexdigest()
        if drop_intent:
            try:
                _ = unit_names.name(unit)
            except unit_names.BadName as error:
                raise Refusal(str(error)) from error
            with staff.slot_operation(claim, unit):
                path = unit_intent_path(production, unit)
                if isinstance(read_pilot_approval(path), ConfirmedPilotPublication):
                    raise Refusal(f"{unit}: cannot drop a launch intent with a confirmed pilot publication")
                _clear_unit_intent(production, unit)
            print(f"{unit}: launch intent cleared")
            return 0
        snapshot = None
        codex_start = False
        if test_role:
            pilot_retry = not isinstance(read_pilot_approval(unit_intent_path(production, unit)), NoPilotLaunch)
            if not pilot_retry:
                snapshot = unit_profile_snapshot()
            request = launch_request(args, record=initial, allow_namesakes=pilot_retry, profile_snapshot=snapshot)
        else:
            request = launch_request(args, record=initial)
            if not casting:
                with staff.slot_operation(claim, unit):
                    codex_start = live_codex_start(production, unit, initial, native)
        # These starts save their profile in an intent and hold the claim of the unit name.
        saves_intent = casting or codex_start
        named_launch = request.allow_namesakes or saves_intent
        session = request.session
        names = admission_names(request, initial, preflight=True)
        with (nullcontext() if preview else build_folders.hold_publication_names(names, wait=True),
              ExitStack() as publication_scope,
              (staff.slot_operation(claim, unit) if not preview and named_launch and isinstance(session, ResumedSession)
               else nullcontext()),
              (nullcontext(initial) if preview else staff.session_operation(session.session_id, native_key=moves.native_row_key(session.session_id))
               if isinstance(session, ResumedSession) else staff.slot_operation(claim, request.unit_id)
               if named_launch else staff.row_operation(request.unit_id)) as locked):
            identity_record = (locked if isinstance(locked, staff.StaffSnapshot) else
                               staff.authority_snapshot() if named_launch else staff.initial_snapshot())
            unit_kind = _unit_admission_kind(request.production, request.unit_id, identity_record, native)
            test_role = development_roles.is_test_kind(unit_kind)
            if candidate and not test_role:
                raise Refusal(f"The staff record classifies {request.unit_id} as a live unit. "
                              + f"Run {_retry_without_profile(argv)}.")
            named_launch = named_launch and test_role
            if test_role and not preview:
                _move_legacy_opening(request.production, request.unit_id, identity_record, unit_kind)
            if named_launch and not preview:
                _clear_retired_pilot_intent(request.production, request.unit_id, identity_record)
            request = replace(launch_request(args, record=identity_record, allow_namesakes=named_launch), source=source_cast)
            named_launch = request.allow_namesakes or saves_intent
            explicit_autocompact = cast(str, args.autocompact)
            if (explicit_autocompact and isinstance(request.session, ResumedSession)
                    and isinstance(request.session.handoff, ResumeStoppedSession)
                    and registered_unit(request, identity_record)
                    and not pending_opening(request.production, request.unit, request.session.session_id, unit_kind=request.unit_kind)):
                # Setting a registered unit's window is not new work: no new-work check or launch applies.
                set_autocompact(request, request.session.session_id, explicit_autocompact)
                return 0
            # Readers import this module from copied trees without accounts.
            from scripts.accounts import accounts

            prior_intent = (member_launch.read_unit_launch_intent(launch_intent_path(request))
                            if named_launch else member_launch.NO_UNIT_LAUNCH_INTENT)
            if (codex_start and native and not request.opening.exists()
                    and isinstance(prior_intent, member_launch.UnitLaunchIntent) and not prior_intent.cast_worktree):
                # The earlier start is complete. This resume uses the current role and account.
                _clear_unit_intent(production, unit)
                prior_intent = member_launch.NO_UNIT_LAUNCH_INTENT
            pilot = read_pilot_approval(launch_intent_path(request)) if named_launch else NoPilotLaunch()
            if candidate and isinstance(pilot, NoPilotLaunch):
                if isinstance(prior_intent, member_launch.UnitLaunchIntent):
                    raise Refusal(f"{unit}: --profile conflicts with the saved launch intent")
                pilot = NewPilotLaunch()
            if named_launch and snapshot is None and isinstance(pilot, (NewPilotLaunch, NoPilotLaunch)):
                snapshot = unit_profile_snapshot()
            intent_id = prior_intent.intent_id if isinstance(prior_intent, member_launch.UnitLaunchIntent) else uuid4().hex
            cast_edit = None
            if isinstance(source_cast, UnitCast):
                saved = source_cast.saved
                if producer_creation.read_record(source_cast.path) != saved:
                    raise Refusal(f"{unit}: the cast changed. Repeat the command.")
                if (not isinstance(pilot, NoPilotLaunch) or (isinstance(prior_intent, member_launch.UnitLaunchIntent)
                        and saved.get("intent_id") != prior_intent.intent_id)):
                    raise Refusal(f"{unit}: finish the pending unit launch before a new cast")
                if request.opening.exists() and not (saved and pending_opening(production, unit, native, unit_kind=unit_kind)):
                    raise Refusal(f"{unit}: finish the pending unit launch before a new cast")
                enrolled = identity_record.by_current_session(native)
                if saved and enrolled is not None and isinstance(saved.get("completed_pane"), str):
                    return _finish_cast(request, source_cast)
                if saved:
                    intent_id = uuid4().hex
                assert snapshot is not None
                if test_role and enrolled is None:
                    staff.require_test_name(unit, identity_record.rows)
                key = registry_rows.RoleKey("unit", (unit,), "model").encoded()
                qualified = registry_rows.RoleKey("unit", (production.name, unit), "model").encoded()
                namesake = any(row.name == unit and row.parent != staff.ReportsTo(production.owner.id)
                               for kind in ("unit", "test_unit") for row in staff.active(identity_record, kind))
                if namesake or any(row.section == "roles" and row.key == qualified for row in snapshot.rows):
                    key = qualified
                change = source_cast.model_row(key)
                cast_edit = models_registry.prepare_cast_profile(models_registry.LaunchModelConfiguration(*snapshot), change)
                snapshot = models_registry.ReadOnlyProfileSnapshot(*models_registry.proposed_profile_configuration(cast_edit))
            continued = prior_intent if codex_start else member_launch.NO_UNIT_LAUNCH_INTENT
            if isinstance(continued, member_launch.UnitLaunchIntent):
                preparation = UnitProfilePreparation(
                    unit_profile_owner(production, request.unit_id, identity_record, intent_id),
                    continued.profile, NoUnitProfileEdit())
            else:
                preparation = (prepare_unit_profile(request, identity_record, snapshot, intent_id, candidate, prior_intent, pilot,
                                                    family="codex" if codex_start else "assigned")
                               if named_launch else None)
            director = None
            if preparation is not None:
                settings = preparation.profile.settings
                if isinstance(source_cast, UnitCast):
                    live = source_cast.settings
                    if (settings.kind, settings.model, settings.effort) != (live.kind, live.model, live.effort):
                        command = (f"agents set-model units {live.model} {live.effort} --member {preparation.owner.staff_id}"
                                   if isinstance(preparation.owner, models_registry.EnrolledProfileOwner) else
                                   f"agents cast {native} unit NEW_NAME --showrunner {production.name}")
                        raise Refusal(f"{unit} would start with {settings.model} {settings.effort}, but its session uses "
                                      + f"{live.model} {live.effort}. Run {command}.")
                configuration = (models_registry.LaunchModelConfiguration(*snapshot) if snapshot is not None else
                                 models_registry.FreshLaunchConfiguration())
                director = DirectorAgent(settings.model, Effort(settings.effort), configuration)
            target_account = cast(str, args.account)
            if not target_account and isinstance(prior_intent, member_launch.UnitLaunchIntent):
                target_account = prior_intent.account.label
            target_dir = cast(str, args.config_dir)
            source_fallback = cast(bool, args.source_fallback)
            login = ""
            kept = None
            if (not test_role and not saves_intent and not target_dir and not source_fallback and cast(str | None, args.attach) is None
                    and native in ("", read_opening(request.opening).get("session_id"))):
                kept = kept_claude_start(request.opening)
            if kept is not None and kept.settings is not None:
                director = DirectorAgent(kept.settings.model, Effort(kept.settings.effort))
            if preparation is not None and preparation.profile.settings.kind == "codex":
                if (target_dir or source_fallback) and not isinstance(continued, member_launch.UnitLaunchIntent):
                    raise Refusal("a Codex unit uses the numbered workers account")
                if not casting and isinstance(request.session, ResumedSession) and isinstance(request.session.handoff, AttachRunningSession):
                    raise Refusal("a Codex unit uses --resume")
                if isinstance(continued, member_launch.UnitLaunchIntent):
                    if target_account != continued.account.label or target_dir:
                        print(f"{unit}: the saved start continues on {continued.account.label}")
                    codex_account = accounts.checked_codex_account(continued.account.label)
                else:
                    codex_account = (accounts.select_unit_codex_account(target_account, test_role=True) if test_role
                                     else accounts.select_unit_codex_account(target_account))
                if not isinstance(pilot, NoPilotLaunch):
                    check_pilot_codex_account(codex_account, preparation.profile.settings)
                unit_account = accounts.CodexWorkersAccount(codex_account.label, codex_account.home)
                login = codex_account.login
            elif not isinstance(pilot, NoPilotLaunch):
                if target_dir or source_fallback:
                    raise Refusal("a pilot uses its numbered account")
                label = accounts.profile_preview_account(accounts.read_authoritative_role_map(), "claude", "units",
                                                         requested=target_account, test_role=True)
                unit_account = accounts.NamedAccount(label.label, accounts.claude_account_dir(label.label))
                problems = accounts.check(unit_account.label)
                if problems:
                    raise Refusal(f"unit account {unit_account.label}: {problems[0]}; see Hana console, Accounts")
                login = accounts.claude_login(unit_account.dir)
            else:
                if preview:
                    unit_account = accounts.account_for_group_launch("unit", resume=True, target=target_account,
                                                                     prepare=False, test_role=test_role)
                    prepared = accounts.prepared_account_preview(unit_account.label, resume=True)
                    if isinstance(prepared, accounts.AccountRefused):
                        raise Refusal(prepared.reason)
                elif kept is not None:
                    unit_account = saved_claude_account(kept.home, starts=not kept.runs, resume=True)
                    if target_account not in ("", unit_account.label):
                        print(f"{unit}: the saved start continues on {unit_account.label}")
                else:
                    unit_account = account_for_launch(request, target_account, target_dir,
                                                      source_fallback=source_fallback, test_role=test_role)
                problems = accounts.check(unit_account.label)
                if problems and not (preview and unit_account in accounts.checked_named_accounts(allow_shared_repair=True)):
                    raise Refusal(f"unit account {unit_account.label}: {problems[0]}; see Hana console, Accounts")
                if preparation is not None:
                    login = accounts.claude_login(unit_account.dir)
            if isinstance(source_cast, UnitCast) and not preview:
                assert preparation is not None
                label = accounts.numbered_account_label(unit_account.label, preparation.profile.settings.kind)
                home = unit_account.home if isinstance(unit_account, accounts.CodexWorkersAccount) else unit_account.dir
                _ = accounts.validate_unit_launch_account(member_launch.UnitLaunchIntent(
                    intent_id, production.owner.id, unit, request.plan_cell, request.session_cwd.resolve(),
                    preparation.owner.enrollment_revision, label, home.resolve(), preparation.profile, login))
            explicit_model = cast(str, args.model)
            if explicit_model and isinstance(request.session, NewSession):
                raise Refusal("--model requires --resume")
            resume_autocompact = autocompact_for_resume(request, cast(str, args.autocompact))

            handoff: NoSessionHandoff | StoppedSessionHandoff = NoSessionHandoff()
            ready = preflight(request, unit_account, record=identity_record, director=director)
            if isinstance(source_cast, UnitCast):
                assert preparation is not None and cast_edit is not None
                launch = ready.launch
                model, effort = preparation.profile.settings.model, preparation.profile.settings.effort
                if source_cast.dry_run:
                    print(cast_edit.changes[0].replacement)
                    print(f"Session {native}, tab {source_cast.tab}, pane {source_cast.pane}, folder {launch.session_cwd}")
                    print(f"Unit {launch.unit_id}, showrunner {production.name}, type {launch.unit_type}, plan {launch.plan_cell}")
                    print(f"Branch {launch.branch}, worktree {launch.worktree}")
                    print(f"Account {source_cast.account} -> {unit_account.label}, model {model}, effort {effort}")
                    return 0
                retry = [native, "unit", unit, "--showrunner", production.name,
                         "--unit-type", launch.unit_type]
                if explicit_plan is not None:
                    retry.extend(["--plan", str(explicit_plan)])
                print(f"If the cast stops, run agents cast {shlex.join(retry)}", flush=True)
                if isinstance(prior_intent, member_launch.UnitLaunchIntent):
                    _clear_unit_intent(production, unit)
                    prior_intent = member_launch.NO_UNIT_LAUNCH_INTENT
                producer_creation.write_record(source_cast.path, {
                    "identity": native, "folder": str(launch.session_cwd), "showrunner": production.name,
                    "unit": unit, "unit_type": launch.unit_type, "plan": str(explicit_plan or ""),
                    "kind": source_cast.settings.kind, "model": model, "effort": effort,
                    "tab": source_cast.tab, "pane": source_cast.pane, "terminal": source_cast.terminal,
                    "home": str(source_cast.home),
                    "account": source_cast.account, "intent_id": intent_id})
                _ = source_cast.save_profile(cast_edit)
            if isinstance(request.session, ResumedSession) and isinstance(request.session.handoff, AttachRunningSession):
                source = ready.handoff
                assert isinstance(source, RunningSessionHandoff)
                if isinstance(unit_account, accounts.CodexWorkersAccount):
                    from scripts.agents import stop_resume

                    def check_source(generation: staff.SessionProcessGeneration) -> None:
                        if generation != staff.SessionProcessGeneration(source.pid, source.proc_start):
                            raise Refusal(f"{source.session_id}: the Codex client changed before the stop")

                    stopped = stop_resume.stop(source.session_id, "codex", exact_native=True, on_target=check_source)
                    if not isinstance(stopped, stop_resume.Stopped):
                        raise Refusal(f"{source.session_id}: the Codex client did not stop")
                else:
                    stop_for_attach(source)
                    require_stopped_session(source)
                handoff = StoppedSessionHandoff(source)
                request = replace(request, session=request.session._replace(handoff=ResumeStoppedSession()))

                ready = preflight(request, unit_account, record=identity_record, director=ready.director)
            # A saved Codex start continues in recover_codex_unit.
            continues = (bool(read_opening(request.opening)) if isinstance(unit_account, accounts.CodexWorkersAccount)
                         else kept is not None or isinstance(_pending_launch(request), LivePendingOpening))
            member = _unit_member(production, unit, identity_record, "") if isinstance(request.session, NewSession) else None
            replaced = (member if member is not None and not continues
                        and (isinstance(ready.plan_transition, BriefToPlanTransition) or _holds_replaced_brief(ready.launch, member)) else None)
            if member is not None and not continues and replaced is None:
                require_no_stopped_conversation(member)
            if replaced is not None and isinstance(unit_account, accounts.CodexWorkersAccount):
                _require_stopped_brief(replaced)
            outcome = herdr.PromptNotSubmitted("restore reused a session without submit proof")
            if isinstance(source_cast, UnitCast) and source_cast.saved:
                if identity_record.by_current_session(native) is None:
                    request.opening.unlink(missing_ok=True)
            intent = member_launch.NO_UNIT_LAUNCH_INTENT
            if preparation is not None:
                registry = snapshot.path if snapshot is not None else models_registry.registry_path()
                intent = save_director_intent(request, registry, preparation, intent_id, unit_account, prior_intent, login, pilot)
            request = ready.launch
            launch_options: UnitLaunchOptions = {"test_role": True} if test_role else {}
            if test_role and isinstance(request.session, ResumedSession):
                owner = identity_record.by_current_session(request.session.session_id)
                if (owner is not None and development_roles.base_kind(owner.kind) == "unit" and owner.name == request.unit_id
                        and owner.parent == staff.ReportsTo(request.production.owner.id)
                        and isinstance(owner.run, staff.OpenRun)):
                    launch_options["retained_owner"] = owner
            if isinstance(intent, member_launch.UnitLaunchIntent):
                ready = ready._replace(director=director_agent(request, intent=intent))
            if isinstance(unit_account, accounts.CodexWorkersAccount):
                assert isinstance(intent, member_launch.UnitLaunchIntent)
                reservation = reserve_admission(request, identity_record, publication_scope)
                publish(ready, identity_record)
                try:
                    recovered_codex = recover_codex_unit(request, intent)
                    prompt = prompt_for(request)
                    if casting:
                        from scripts.claude_to_codex.sync import command_for_family

                        command = staff.unit_command(request.unit_type)
                        skill = command_for_family(command, "codex")
                        prompt = prompt.replace(command, skill) if command in prompt else f"{skill} {prompt}"
                    outcome = (launch_session(request, ready.director, prompt, unit_account, intent=intent,
                                              **launch_options)
                               if isinstance(recovered_codex, NoPendingOpening) else recovered_codex)
                    if isinstance(outcome, herdr.PromptNotSubmitted):
                        raise Refusal(outcome.publication_error or outcome.reason)
                    if outcome.publication_error is not None:
                        raise Refusal(outcome.publication_error)
                except EnrolledCodexConversationRunning:
                    raise
                except (Refusal, herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                    if casting:
                        raise
                    retry = shlex.join([str(SCRIPTS / "lib/py"), str(Path(__file__).resolve()), *argv])
                    detail = " ".join(str(error).splitlines())
                    raise Refusal(f"{request.unit_id}: {detail} Run {retry} to retry.") from error
                if reservation is not None:
                    confirm_admission(request, reservation)
                if isinstance(source_cast, UnitCast):
                    return _finish_cast(request, source_cast)
                record(request)
                _clear_unit_intent(request.production, request.unit_id)
                print(f"{request.unit_id} started: {attach_hint(request)}")
                return 0
            if isinstance(request.code_mode, staff.NoCodeMode):
                configuration = ready.director.configuration
                if isinstance(configuration, models_registry.FreshLaunchConfiguration):
                    configuration = models_registry.optional_launch_snapshot()
                    ready = ready._replace(director=ready.director._replace(configuration=configuration))
                # A kept conversation keeps its mode. It changes at its next restart or account move.
                conversation = (request.session.session_id if isinstance(request.session, ResumedSession)
                                else kept.session_id if kept is not None else "")
                request = replace(request, code_mode=code_mode.resume_mode(None, conversation, {})
                                  if conversation else code_mode.start_mode("unit", configuration))
                ready = ready._replace(launch=request)
            pending = _pending_launch(request)
            if isinstance(pending, DeadPendingOpening):
                fields = read_opening(pending.record) if isinstance(source_cast, UnitCast) else {}
                if fields and "prompt_confirmed_at" not in fields and isinstance(intent, member_launch.UnitLaunchIntent):
                    transcript = herdr.SessionTranscript(intent.home, fields["session_id"])
                    receipt = herdr.submitted_prompt(transcript, fields["prompt"], datetime.fromisoformat(fields["launched_at"]))
                    if isinstance(receipt, herdr.PromptSubmitted):
                        fields["prompt_confirmed_at"] = receipt.at.isoformat()
                        write_text_atomic(pending.record, json.dumps(fields) + "\n")
                if "prompt_confirmed_at" not in fields and kept is None:
                    pending.record.unlink()
            labeled_session = launched_unit(request)
            stopped_tab: LabeledSessionFound | NoLabeledSession = NoLabeledSession()
            if (
                (isinstance(request.session, ResumedSession) or kept is not None or replaced is not None)
                and isinstance(labeled_session, LabeledSessionFound)
            ):
                unit = labeled_session.unit
                if isinstance(unit.claude, unit_lookup.ClaudeUnknown):
                    raise Refusal(
                        f"cannot tell whether Claude runs in session {unit.place.session}: "
                        + unit.claude.reason
                    )
                if isinstance(unit.claude, unit_lookup.ClaudeNotRunning):
                    stopped_tab = labeled_session
                    labeled_session = NoLabeledSession()
            if isinstance(handoff, StoppedSessionHandoff) and isinstance(labeled_session, LabeledSessionFound):
                raise Refusal(f"cannot attach {handoff.session_id}: unit tab already runs")
            if isinstance(labeled_session, LabeledSessionFound):
                retry = shlex.join(["add_unit.py", *argv])
                if isinstance(ready.row, NoUnitRow):
                    raise Refusal(f"unit {request.identity.unit} already runs in session {labeled_session.unit.place.session} "
                                  + f"but has no .unit.toml; end that session, then run {retry}")
                if isinstance(ready.plan_transition, BriefToPlanTransition):
                    raise _running_brief(request.identity.unit)
            if replaced is not None:
                _require_stopped_brief(replaced)
            reservation = reserve_admission(request, identity_record, publication_scope)
            publish(ready, identity_record)
            if isinstance(stopped_tab, LabeledSessionFound):
                place = stopped_tab.unit.place
                try:
                    herdr.close_agent(place.session, place.pane)
                except herdr_types.HerdrFailure as error:
                    raise Refusal(f"cannot end session {place.session}: {error}") from error
            if cast(str, args.autocompact) and isinstance(request.session, ResumedSession):
                autocompact.record(request.session.session_id, cast(str, args.autocompact))
            if isinstance(labeled_session, NoLabeledSession):
                prompt = prompt_for(request)
                target = unit_account.label if isinstance(request.session, ResumedSession) else ""
                if isinstance(intent, member_launch.UnitLaunchIntent):
                    outcome = launch_session(request, ready.director, prompt, unit_account, target=target,
                        model=explicit_model, autocompact_window=resume_autocompact, intent=intent, **launch_options)
                else:
                    if kept is not None:
                        launch_options["kept"] = kept
                    outcome = launch_session(request, ready.director, prompt, unit_account, target=target,
                        model=explicit_model, autocompact_window=resume_autocompact, **launch_options)
            elif request.opening.exists():
                recovered = finish_opening(request, labeled_session, intent=intent)
                if not isinstance(recovered, NoPendingOpening):
                    outcome = recovered
                if isinstance(recovered, herdr.PromptNotSubmitted):
                    raise Refusal(f"{request.identity.unit}: opening prompt not submitted: {recovered.reason}")
            if isinstance(outcome, herdr.ClaudeTrustNotWritten):
                return 1
            if outcome.state == "confirmed" and outcome.publication_error is not None:
                raise RuntimeError(f"{request.identity.unit}: staff publication failed: {outcome.publication_error}")
            if outcome.state != "confirmed" and isinstance(labeled_session, NoLabeledSession):
                if isinstance(handoff, StoppedSessionHandoff):
                    raise Refusal(f"ATTACH UNPROVEN for {handoff.session_id}: opening prompt not submitted: {outcome.reason}")
                raise RuntimeError(f"{request.identity.unit}: opening prompt not submitted: {outcome.reason}"
                                   + close_unsent_session(request, outcome))
            if reservation is not None:
                confirm_admission(request, reservation)
            if isinstance(source_cast, UnitCast):
                if isinstance(handoff, StoppedSessionHandoff):
                    assert isinstance(unit_account, accounts.NamedAccount)
                    _ = finish_attach(handoff, unit_account, outcome, request.timeout)
                return _finish_cast(request, source_cast)
            if isinstance(handoff, StoppedSessionHandoff):
                assert isinstance(unit_account, accounts.NamedAccount)
                pid = finish_attach(handoff, unit_account, outcome, request.timeout)
                record(request)
                if isinstance(intent, member_launch.UnitLaunchIntent):
                    _clear_unit_intent(request.production, request.unit_id)
                print(f"attached {handoff.session_id} as {request.identity.unit}: one process, pid {pid}")
                return 0
            if isinstance(intent, member_launch.NoUnitLaunchIntent):
                _ = wait_for_remote_control(request)
            record(request)
            if isinstance(intent, member_launch.UnitLaunchIntent):
                _clear_unit_intent(request.production, request.unit_id)
            print(f"{request.identity.unit} started: {attach_hint(request)}")
            return 0
    except herdr.AgentNotReady as error:
        print(f"add_unit: the session is not ready:\n{error.screen}", file=sys.stderr)
        return 1
    except (staff.StaffRefused, staff.StaffUnreadable):
        raise
    except (Refusal, unit_config.ConfigRefused, git_exclude.ExcludeRefused) as error:
        print(f"add_unit: {error}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError, subprocess.SubprocessError, RuntimeError, ValueError, herdr_types.HerdrFailure) as error:
        detail = str(error)
        print(f"add_unit: {detail}", file=sys.stderr)
        return 1


def main(argv: list[str], *, source: LaunchSource = ORDINARY_LAUNCH) -> int:
    def run() -> int:
        with nullcontext() if isinstance(source, UnitCast) and source.dry_run else staff.operation():
            if argv[:1] == ["--pilot-assignment"]:
                return _pilot_assignment_command(argv[1:])
            return _main(argv, source)
    return staff.cli_result(run)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
