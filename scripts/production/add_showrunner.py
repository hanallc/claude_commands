#!/usr/bin/env python3
"""Start a showrunner in a named herdr session.

Usage: add_showrunner.py --production <child staff name> [--model <id> --effort <level>]
                         [--doc <path> [--log <relative path>]] [--resume <session id> --cwd <dir> [--account <label> | --config-dir <dir>]] [--check]

A test producer starts a root showrunner. A showrunner starts a child showrunner.
The session uses the staff name and starts in the production checkout.
Claude receives `/showrunner:produce <doc>`. Codex receives `$showrunner-produce <doc>`.
The --resume option adds ` resume` to the prompt.
The session carries no unit mark. The stored kind sets the account route for a resumed showrunner.
A new showrunner takes its test status from the caller.
When a child registers an update timer, the command attaches it to the caller.
Use --check to check the launch without starting a session.
The launch writes folder trust in the selected account before Claude starts.

Exit 0 when a root starts, a child attaches, or --check succeeds.
Exit 1 when the child stays open without attaching. Exit 2 on a refusal.
Exit 3 (SESSION_NOT_READY) when the command cannot confirm the opening prompt.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass


import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict, cast

from scripts.claude_to_codex.sync import command_for_family
from scripts.production import add_unit, completion_receipt, development_roles, session_staff, staff
from scripts.herdr import herdr_types
from scripts.lib import conf, models_registry
from scripts.lib.atomic_file import write_text_atomic
from scripts.agents.remote import local_machine
from scripts.agents import code_mode, member_launch
from scripts.production.staff_sources import ensure_staff_showrunner as ensure_staff_showrunner

from scripts.production import showrunners
from scripts.production import showrunner_tree
from scripts.production.production_doc import DefaultShowrunnerLog, LegacyProduction, Production, ProductionDocument, Refusal, read_new_production, read_production
from scripts.herdr import pane_reader, herdr, pane_launch

if TYPE_CHECKING:
    from scripts.accounts.accounts import ClaudeLaunchAccount, CodexWorkersAccount

WAIT_S = float(os.environ.get("ADD_SHOWRUNNER_WAIT_S") or 180)
# The session registry has no notification interface; callers may choose its retry interval.
POLL_S = float(os.environ.get("ADD_SHOWRUNNER_POLL_S") or 2.0)
SESSION_NOT_READY = 3


@dataclass(frozen=True)
class CallerParent:
    """Use the session that runs the script."""


@dataclass(frozen=True)
class StaffParent:
    name: str
    retry: str


CALLER = CallerParent()
type Parent = CallerParent | StaffParent


@dataclass(frozen=True)
class EndingUnitTab:
    """The unit's tab that closes before the child's showrunner starts."""

    pane_id: str


@dataclass(frozen=True)
class NoEndingTab:
    """Every open tab remains in place when the child's showrunner starts."""


EndingTab = EndingUnitTab | NoEndingTab
NO_ENDING_TAB = NoEndingTab()
NO_CODE_MODE = staff.NoCodeMode()


@dataclass(frozen=True)
class ShowrunnerLaunch:
    session_id: str
    config_dir: Path
    started_at: datetime

    @classmethod
    def from_receipt(cls, receipt: completion_receipt.OwnedReceipt | completion_receipt.UnpublishedReceipt) -> ShowrunnerLaunch:
        started_at = receipt.fields.get("started_at")
        if isinstance(receipt, completion_receipt.OwnedReceipt):
            session_id = receipt.owner.current_session
            home = receipt.owner.home
            config_dir = str(home.path) if isinstance(home, staff.SessionHome) else ""
        else:
            session_id = receipt.identity
            config_dir = receipt.fields.get("config_dir")
        if (not session_id or not isinstance(config_dir, str) or not config_dir
                or not isinstance(started_at, str) or not started_at):
            raise Refusal("showrunner receipt has no launch identity")
        return cls(session_id, Path(config_dir), datetime.fromisoformat(started_at))


@dataclass(frozen=True)
class NewShowrunnerLaunch:
    pass


NEW_SHOWRUNNER_LAUNCH = NewShowrunnerLaunch()


class ShowrunnerLaunchOptions(TypedDict, total=False):
    test_role: bool
    retained_owner: staff.StaffRow
    receipt_caller: str


def finish_publication(receipt: completion_receipt.OwnedReceipt) -> completion_receipt.OwnedReceipt:
    """Complete an unknown staff home, then remove the admitted launch copies."""
    owner = receipt.owner
    config_dir = receipt.fields.get("config_dir")
    if isinstance(owner.home, staff.HomeUnknown) and config_dir is not None:
        if not isinstance(config_dir, str) or not config_dir or not Path(config_dir).is_absolute():
            raise Refusal("showrunner receipt has no launch home")
        owner = staff.set_home(owner.id, staff.SessionHome(Path(config_dir)), only_unknown=True)
    fields = {key: value for key, value in receipt.fields.items() if key not in ("session_id", "doc", "config_dir", "showrunner_log")}
    if fields == receipt.fields:
        return receipt
    path = showrunners.SHOWRUNNER_STATE_DIR / owner.id / "add_showrunner.json"
    completion_receipt.write_receipt(path, owner.id, fields)
    return completion_receipt.OwnedReceipt(owner, fields)


def launch_place(identity: ShowrunnerLaunch) -> herdr.HerdrPlace | pane_reader.NotInHerdr:
    from scripts.message import sessions

    observed = sessions.session_liveness(identity.session_id)
    if isinstance(observed, sessions.SessionLivenessUnknown):
        raise Refusal(f"cannot locate session {identity.session_id}: {observed.reason}")
    if isinstance(observed, sessions.SessionNotLive):
        return pane_reader.NotInHerdr()
    place = pane_reader.process_placement(observed.pid)
    if isinstance(place, pane_reader.UnprovedHerdrPlacement):
        raise Refusal(place.reason)
    if isinstance(place, pane_reader.NotInHerdr):
        raise Refusal(f"session {identity.session_id} runs outside herdr")
    return place


def codex_launch_place(identity: ShowrunnerLaunch) -> herdr.HerdrPlace | pane_reader.NotInHerdr:
    observed = herdr.read_conversation(identity.session_id, "codex")
    if isinstance(observed, herdr.StoppedConversation):
        return pane_reader.NotInHerdr()
    if not isinstance(observed, herdr.LiveConversation) or len(observed.pids) != 1:
        raise Refusal(f"{identity.session_id}: no unique Codex process")
    place = pane_reader.process_placement(observed.pids[0])
    if not isinstance(place, herdr.HerdrPlace):
        raise Refusal(f"{identity.session_id}: the Codex pane is unavailable")
    return place


def running(production_name: str) -> bool:
    """Whether the production's showrunner runs now: it has an update timer and that timer's session is live.

    A timer alone is not a running showrunner: it outlives a session that ended, which --resume restarts.
    Raises OSError when the session records cannot say.
    """
    return bool(showrunners.current_address(production_name))


def checked(child: ProductionDocument, caller: str | staff.StaffRow, ending: EndingTab = NO_ENDING_TAB,
            start_in: Path | None = None, *, config_dir: Path) -> None:
    """Check whether `child` can start; raise Refusal naming what is in the way.

    `ending` identifies the unit's tab that closes before launch, or says no tab ends.
    """
    del start_in, config_dir

    if isinstance(caller, str):
        if not caller:
            raise Refusal(f"this session runs no production, so it has nothing to attach {child.name} to. "
                          + "Run this command from a showrunner or test producer session. "
                          + f"For a live root, run `/showrunner:produce {child.doc}` in a session on the production merge branch.")
        if child.name == caller:
            raise Refusal(f"{child.name} is this session's own production")
        if caller in showrunner_tree.descendants_of(child.name, record=staff.initial_snapshot()):
            raise Refusal(f"{caller} already reports to {child.name}, directly or through others")
    try:
        taken = running(child.name)
    except OSError as error:
        raise Refusal(str(error)) from error
    if taken:
        raise Refusal(f"{child.name} already has a running showrunner")
    try:
        if herdr_tab_open(child.name, ending):
            raise Refusal(f"a tab named {child.name} is already open in herdr session {herdr.shared_session()}")
    except herdr_types.HerdrFailure as error:
        raise Refusal(str(error)) from error


def herdr_tab_open(name: str, ending: EndingTab) -> bool:
    """Find the showrunner's native pane or retained shell after the ending pane closes.

    The unit in the ending pane becomes this showrunner, so its other retained shells count too.
    """
    shared = herdr.shared_session()
    if not any(session["name"] == shared for session in herdr.live_sessions()):
        return False
    client = herdr.Herdr(shared)
    record = staff.initial_snapshot()
    entries = pane_launch.read(pane_launch.record_directory() / f"{shared}.json")
    references = pane_launch.named_references(name, record, entries)
    showrunner = {reference for reference in references
                  if isinstance(reference, pane_launch.NativeLaunchReference)
                  or (owner := record.by_id(reference.id)) is not None and development_roles.base_kind(owner.kind) == "showrunner"}
    panes: list[dict[str, object]] = [dict(pane) for pane in client.panes()]
    if isinstance(ending, EndingUnitTab):
        ends = [pane for pane in panes if pane["pane_id"] == ending.pane_id]
        showrunner.update(pane_launch.StaffLaunchReference(owner) for owner in client.scan_row_panes(record, ends).found)
        panes = [pane for pane in panes if pane["pane_id"] != ending.pane_id]
    evidence = pane_launch.NativePaneEvidence(panes, client.scan_row_panes(record, panes))
    return any(pane_launch.reference_panes(reference, record, client, entries, evidence=evidence) for reference in showrunner)


def account_directory(selected: ClaudeLaunchAccount) -> Path:
    return selected.dir


def account_for_launch(resume: str | None, target: str = "", config_dir: str = "", *,
                       test_role: bool = False) -> ClaudeLaunchAccount:
    """Select the account for a new or resumed showrunner."""
    from scripts.accounts import accounts
    try:
        if test_role:
            return accounts.account_for_group_launch("showrunner", resume=bool(resume),
                                                     target=target, config_dir=config_dir, test_role=True)
        return accounts.account_for_group_launch("showrunner", resume=bool(resume),
                                                 target=target, config_dir=config_dir)
    except accounts.AccountsError as error:
        raise Refusal(str(error)) from error


@dataclass(frozen=True)
class KeptStart:
    """The saved start that a repeat for a live showrunner continues."""

    family: Literal["claude", "codex"]
    home: Path
    profile: models_registry.ResolvedProfile | None
    owner: staff.StaffRow | None = None
    complete: bool = False


def saved_profile_fields(profile: models_registry.ResolvedProfile) -> dict[str, str]:
    settings = profile.settings
    return {"profile": profile.triple.value(), "model": settings.model, "effort": settings.effort,
            "service_tier": settings.service_tier}


def saved_profile(fields: Mapping[str, object], revision: str) -> models_registry.ResolvedProfile:
    """Read the settings of an interrupted start. An older record has only the profile."""
    triple = models_registry.parse_role_profile(str(fields["profile"]))
    effort = triple.effort.name if isinstance(triple.effort, models_registry.ConfiguredEffort) else ""
    settings = models_registry.LaunchSettings(triple.family, str(fields.get("model", triple.model)),
                                              str(fields.get("effort", effort)), str(fields.get("service_tier", "")))
    return models_registry.ResolvedProfile(triple, "showrunner.model", settings.model, revision, settings)


def kept_launch(saved: completion_receipt.OwnedReceipt | completion_receipt.UnpublishedReceipt,
                identity: ShowrunnerLaunch, revision: str
                ) -> tuple[KeptStart | None, herdr.HerdrPlace | pane_reader.NotInHerdr]:
    """Keep a saved launch that has a conversation or a process."""
    fields = saved.fields
    owner = saved.owner if isinstance(saved, completion_receipt.OwnedReceipt) else None
    family: Literal["claude", "codex"] = "codex" if fields.get("family") == "codex" else "claude"
    if owner is not None and isinstance(owner.ownership, staff.RecordedOwnership):
        family = models_registry.conversation_family(owner)
    place = codex_launch_place(identity) if family == "codex" else launch_place(identity)
    if (family == "claude" and isinstance(place, pane_reader.NotInHerdr)
            and not add_unit.has_conversation(identity.session_id)):
        return None, place
    profile = saved_profile(fields, revision) if str(fields.get("profile")).startswith(f"{family}:") else None
    complete = fields.get("unfinished") is not True and isinstance(place, pane_reader.NotInHerdr)
    return KeptStart(family, identity.config_dir, profile, owner, complete), place


def kept_account(kept: KeptStart, *, starts: bool, resume: bool) -> ClaudeLaunchAccount | CodexWorkersAccount:
    """Read the account of a saved start from its home."""
    if kept.family == "codex":
        from scripts.accounts import accounts

        codex = accounts.checked_codex_account(accounts.codex_home_label(kept.home))
        if codex.home.resolve() != kept.home.resolve():
            raise Refusal(f"{kept.home}: the account home of the saved start changed")
        return accounts.CodexWorkersAccount(codex.label, kept.home)
    return add_unit.saved_claude_account(kept.home, starts=starts, resume=resume)


def pending_codex_claim(child: ProductionDocument) -> Path:
    key = sha256(str(child.doc).encode()).hexdigest()
    return showrunners.SHOWRUNNER_STATE_DIR / "pending-codex" / f"{key}.json"


def recover_pending_codex(child: ProductionDocument, caller: str, resume: str, home: Path,
                          settings: models_registry.ResolvedProfile, where: Path,
                          ) -> tuple[add_unit.VerifiedCodexLaunch, datetime, str] | pane_reader.NotInHerdr:
    path = pending_codex_claim(child)
    fields = add_unit.read_opening(path)
    if not fields:
        return pane_reader.NotInHerdr()
    place = herdr.HerdrPlace(fields["herdr_session"], fields["pane"])
    client = herdr.Herdr(place.session)
    row = client.pane_row(place.pane)
    if isinstance(row, pane_reader.NoPane):
        path.unlink()
        return pane_reader.NotInHerdr()
    if (fields.get("caller"), fields.get("resume"), fields.get("home"), fields.get("profile")) != (
            caller, resume, str(home), settings.triple.value()):
        raise Refusal(f"{child.name}: the pending Codex launch binding changed")
    previous_terminal = fields.get("terminal")
    if previous_terminal and row.get("terminal_id") != previous_terminal:
        raise Refusal(f"{child.name}: the pending Codex terminal changed")
    if isinstance(client.pane_activity(place.pane), herdr.PaneAtShell):
        path.unlink()
        return pane_reader.NotInHerdr()
    if not previous_terminal:
        raise Refusal(f"{child.name}: the pending Codex launch has no saved terminal ID")
    pane, _ = add_unit.complete_codex_first_turn(client, fields, home, where, settings.settings,
                                                 conf.read("direct").number("worker_first_turn_seconds"), child.name)
    if resume and pane.transcript.session_id != resume:
        raise Refusal(f"{child.name}: the Codex pane resumed another session")
    return pane, datetime.fromisoformat(fields["started_at"]), previous_terminal


def opening_prompt(doc: Path, family: Literal["claude", "codex"], resuming: bool) -> str:
    command = command_for_family("/showrunner:produce", family)
    return f"{command} {doc}" + (" resume" if resuming else "")


def launch(child: ProductionDocument, model: str, effort: str, resume: str | None, cwd: Path,
           selected: ClaudeLaunchAccount | CodexWorkersAccount,
           *, identity: ShowrunnerLaunch | NewShowrunnerLaunch = NEW_SHOWRUNNER_LAUNCH,
           before_prompt: Callable[[herdr.SessionTranscript], object] | None = None,
           configuration: models_registry.LaunchModelConfiguration | None = None,
           profile: models_registry.ResolvedProfile | None = None,
           retained_owner: staff.StaffRow | None = None,
           test_role: bool = False, receipt_caller: str = "",
           bind_recipient: Callable[[herdr.ClaimedPromptRecipient], None] | None = None,
           before_type: Callable[[], None] | None = None,
           opening_receipt: herdr.PromptSubmitted | None = None, continues: bool = False, kept: bool = False,
           mode: staff.CodeMode | staff.NoCodeMode = NO_CODE_MODE) -> herdr.PromptSubmitOutcome:
    """Start once and prove the opening prompt reached this showrunner's transcript."""
    from scripts.accounts import accounts
    from scripts.whoami.account import named_account_environment

    session_id = identity.session_id if isinstance(identity, ShowrunnerLaunch) else resume or ""
    configuration = models_registry.optional_launch_snapshot() if configuration is None else configuration
    retained_environment: dict[str, str] = {}
    if retained_owner is not None and retained_owner.current_session == session_id:
        from scripts.direct import phase_reservation

        retained_environment = phase_reservation.retained_phase_environment(retained_owner)
    if isinstance(selected, accounts.CodexWorkersAccount):
        assert profile is not None
        settings = profile.settings
        configured = member_launch.ConfiguredLaunch(accounts.numbered_account_label(selected.label, "codex"),
            member_launch.ModelId(settings.model), member_launch.Effort(settings.effort), selected.home)
        def publish(observed: herdr.SessionTranscript) -> object:
            if before_prompt is not None:
                return before_prompt(observed)
            return ensure_staff_showrunner(child, runtime_id=observed.session_id)

        def remember_pending(place: herdr.HerdrPlace, at: datetime, launch_fields: dict[str, str]) -> None:
            path = pending_codex_claim(child)
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                terminal = herdr.Herdr(place.session).command_terminal(place.pane)
            except herdr_types.HerdrFailure:
                terminal = ""
            write_text_atomic(path, json.dumps({
                **launch_fields, "caller": receipt_caller or showrunners.own_name(), "resume": resume or "", "home": str(selected.home),
                **saved_profile_fields(profile), "started_at": at.isoformat(),
                "herdr_session": place.session, "pane": place.pane,
                "terminal": terminal,
            }) + "\n")

        return add_unit.launch_codex_director(child.name, child.name, child.name, cwd,
            opening_prompt(child.doc, "codex", bool(resume)), selected.home, settings,
            configuration.environment(retained_environment), configured, 90_000, publish,
            resume=session_id if continues or opening_receipt is not None else resume or "",
            remember_pending=remember_pending,
            bind_recipient=bind_recipient, before_type=before_type, opening_receipt=opening_receipt)
    transcript = herdr.SessionTranscript(selected.dir, session_id)
    resuming = bool(resume) or isinstance(identity, ShowrunnerLaunch) and add_unit.has_conversation(session_id)
    if not resuming:
        transcript = herdr.SessionTranscript(selected.dir, "")
    prompt = opening_prompt(child.doc, "claude", resuming)
    owner = retained_owner if retained_environment else staff.initial_snapshot().by_current_session(session_id)
    configured = (member_launch.ConfiguredLaunch(accounts.numbered_account_label(selected.label, "claude"),
                    member_launch.ModelId(profile.settings.model), member_launch.Effort(profile.settings.effort), selected.dir)
                  if profile is not None else
                  member_launch.configured_launch(owner.id, resume_family="claude" if resuming else "assigned")
                  if owner is not None and development_roles.base_kind(owner.kind) == "showrunner"
                  else member_launch.director_launch("showrunner", test_role=test_role))
    if (model and model != configured.model) or (effort and effort != configured.effort):
        print(f"{child.name}: configured {configured.account.label}, {configured.model}, {configured.effort}. "
              + "Use /set_model, then restart to change the model or effort.", file=sys.stderr)
    arguments = configured.arguments()
    if resuming:
        arguments.extend(["--resume", session_id])
    from scripts.agents.launch_names import LaunchNames

    name = LaunchNames.read().name(session_id, child.name)
    arguments.extend([*code_mode.launch_form(mode, name, remote_control=True),
                      *models_registry.compact_window_arguments("showrunner", configuration=configuration,
                          instance=child.name),
                      "--settings", '{"disableAgentView": true}'])
    environment = {"ENABLE_TOOL_SEARCH": "true"}
    environment.update(named_account_environment(selected.dir))
    environment.update(retained_environment)
    environment = code_mode.launch_environment(mode, environment)
    code_mode.ensure_launch(environment)
    host = herdr.shared_session()
    _ = herdr.start_server(host, 90_000)
    with member_launch.bind_kept_launch(configured if kept else None) as binding:
        launched = herdr.launch_agent(host, child.name, name, str(cwd),
            configuration.environment({**environment, **binding}), kind="claude", agent=name, agent_arguments=arguments,
            opening=herdr.OpeningPrompt(prompt, transcript,
                before_prompt if before_prompt is not None else
                lambda observed: ensure_staff_showrunner(child, runtime_id=observed.session_id)), timeout_ms=90_000,
            configured=configured)
    if isinstance(launched, herdr.nix_env.Refused):
        raise herdr_types.HerdrFailure(launched.reason)
    outcome = launched.outcome
    return (outcome if isinstance(outcome, (herdr.PromptSubmitted, herdr.PromptNotSubmitted))
            else herdr.PromptNotSubmitted("launcher supplied no submit proof"))


def _recorded_showrunner(name: str, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    try:
        return staff.showrunner_owner(name, record)
    except ValueError:
        return None


def showrunner_profile(name: str, owner: staff.StaffRow | None, record: staff.StaffSnapshot,
                       configuration: models_registry.LaunchModelConfiguration, *,
                       family: models_registry.ProfileFamily = "assigned",
                       member: staff.StaffRow | None = None) -> models_registry.ResolvedProfile:
    """Read the profile of a showrunner. `member` is the row of a resumed conversation."""
    owner = owner if owner is not None else _recorded_showrunner(name, record)
    if owner is None:
        with add_unit.model_errors("showrunners"):
            return member_launch.profile_or_saved_launch(
                lambda: models_registry.resolve_profile("showrunner", name, "", "", "", configuration, requested_family=family),
                member, family, "showrunner.model", configuration.revision)
    profile_owner = models_registry.resolve_profile_owner("showrunner", owner.id, record)
    with add_unit.model_errors("showrunners"):
        return member_launch.profile_or_saved_launch(
            lambda: models_registry.resolve_owned_profile(profile_owner, configuration, requested_family=family),
            member, family, profile_owner.key, configuration.revision)


def showrunner_appeared(production_name: str) -> bool:
    """Wait for the started session to run the production.

    A session record being written as it is read makes one look unreadable, so an unreadable registry is
    tried again until the deadline (G1 live check, 2026-10-13: the wait gave up while the child opened).
    Raises OSError when the last look, at the deadline, still cannot say.
    """
    deadline = time.monotonic() + WAIT_S
    while True:
        unreadable: OSError | None = None
        try:
            if running(production_name):
                return True
        except OSError as error:
            unreadable = error
        if time.monotonic() >= deadline:
            if unreadable is not None:
                raise unreadable
            return False
        time.sleep(POLL_S)



def _main(argv: list[str], parent_source: Parent) -> int:
    parser = argparse.ArgumentParser(description="Start and attach a child showrunner in herdr. "
                                     + "A test producer can start a root showrunner.")
    _ = parser.add_argument("--production", required=True)
    _ = parser.add_argument("--doc", type=Path, help="the production doc; needed only when the showrunner has no staff row yet")
    _ = parser.add_argument("--log", type=Path, help="the log path relative to the showrunner checkout")
    _ = parser.add_argument("--model", default="", help="override the showrunner model")
    _ = parser.add_argument("--effort", default="", help="override the showrunner effort")
    _ = parser.add_argument("--resume", help="the session id to resume; needs --cwd")
    _ = parser.add_argument("--account", default="", help="with --resume: retained or selected account")
    _ = parser.add_argument("--config-dir", default="", help="with --resume: retained config directory")
    _ = parser.add_argument("--cwd", type=Path, help="with --resume: the directory that session ran in")
    _ = parser.add_argument("--check", action="store_true", help="run every refusal and start nothing")
    args = parser.parse_args(argv)
    resume = cast(str | None, args.resume)
    cwd = cast(Path | None, args.cwd)
    if (resume is None) != (cwd is None):
        parser.error("--resume and --cwd go together")
    model, effort = cast(str, args.model), cast(str, args.effort)
    if bool(model) != bool(effort):
        parser.error("--model and --effort go together")
    caller = parent_source.name if isinstance(parent_source, StaffParent) else showrunners.own_name()
    try:
        from scripts.accounts import accounts

        configuration = models_registry.optional_launch_snapshot() if model else models_registry.launch_snapshot()
        record = staff.initial_snapshot()
        requester = record.by_current_session(staff.runtime_id()) if not caller else None
        producer = requester if requester is not None and requester.kind == "test_producer" else None
        receipt_caller = producer.id if producer is not None else caller
        name = cast(str, args.production)
        doc = cast(Path | None, args.doc)
        log = cast(Path | None, args.log)
        binding = staff.ShowrunnerLog(log) if log is not None else DefaultShowrunnerLog.NEW_PRODUCTION
        existing = any(development_roles.base_kind(row.kind) == "showrunner" and (row.name == name or row.id == name) for row in record.rows)
        child = read_new_production(doc, name, log=binding) if doc and not existing else read_production(name, record=record)
        if existing and isinstance(binding, staff.ShowrunnerLog) and child.log_binding != binding:
            raise Refusal(f"{child.name}: --log differs from the staff record")
        if not existing:
            from scripts.production.production_lifecycle import require_new_document

            require_new_document(child)
        where = (cwd if cwd is not None and isinstance(child.enrolled_main, LegacyProduction)
                 else session_staff.production_session_directory(child.doc))
        owner = (child.owner if isinstance(child, Production)
                 else record.by_doc(local_machine(), child.doc) or _recorded_showrunner(child.name, record))
        role_owner = owner if owner is not None else producer
        if role_owner is None and caller:
            parent = record.by_current_session(staff.runtime_id())
            role_owner = (parent if parent is not None and parent.name == caller
                          and development_roles.base_kind(parent.kind) == "showrunner"
                          else _recorded_showrunner(caller, record))
        test_role = role_owner is not None and development_roles.is_test_kind(role_owner.kind)
        member = record.by_current_session(resume) if resume else None
        saved: completion_receipt.OwnedReceipt | completion_receipt.UnpublishedReceipt | completion_receipt.NoReceipt = completion_receipt.NoReceipt()
        if owner is not None:
            receipt = showrunners.SHOWRUNNER_STATE_DIR / owner.id / "add_showrunner.json"
            saved = completion_receipt.read_launch_receipt(receipt, record)
        else:
            for receipt in sorted(showrunners.SHOWRUNNER_STATE_DIR.glob("*/add_showrunner.json")):
                candidate = completion_receipt.read_launch_receipt(receipt, record)
                if isinstance(candidate, completion_receipt.UnpublishedReceipt) and candidate.fields.get("doc") == str(child.doc):
                    if not isinstance(saved, completion_receipt.NoReceipt):
                        raise Refusal(f"{child.doc}: several unpublished launches")
                    saved = candidate
        check = cast(bool, args.check)
        live = not test_role and not check
        matched: completion_receipt.OwnedReceipt | completion_receipt.UnpublishedReceipt | None = None
        identity: ShowrunnerLaunch | NewShowrunnerLaunch = NEW_SHOWRUNNER_LAUNCH
        place: herdr.HerdrPlace | pane_reader.NotInHerdr = pane_reader.NotInHerdr()
        kept: KeptStart | None = None
        if isinstance(saved, (completion_receipt.OwnedReceipt, completion_receipt.UnpublishedReceipt)) and not check:
            fields = saved.fields
            if isinstance(saved, completion_receipt.UnpublishedReceipt) and isinstance(fields.get("showrunner_log"), str):
                retained_log = staff.ShowrunnerLog(Path(cast(str, fields["showrunner_log"])))
                if isinstance(binding, staff.ShowrunnerLog) and binding != retained_log:
                    raise Refusal(f"{child.name}: --log differs from the pending launch")
                child = read_new_production(child.doc, child.name, log=retained_log)
            matches = (fields.get("doc") == str(child.doc) if isinstance(saved, completion_receipt.UnpublishedReceipt)
                       else development_roles.base_kind(saved.owner.kind) == "showrunner" and isinstance(saved.owner.doc, (staff.LiveDoc, staff.WrappedDoc))
                       and saved.owner.doc.path == child.doc)
            # A repeat for a live showrunner can omit --resume or name the conversation of the interrupted start.
            conversation = (saved.owner.current_session if isinstance(saved, completion_receipt.OwnedReceipt) else saved.identity)
            if (matches and fields.get("caller") == receipt_caller
                    and (fields.get("resume") == resume or live and (resume is None or (
                        fields.get("unfinished") is True and resume == conversation)))):
                matched = saved
                if live:
                    if isinstance(saved, completion_receipt.OwnedReceipt):
                        matched = saved = finish_publication(saved)
                    resume = cast(str | None, fields.get("resume"))
                    identity = ShowrunnerLaunch.from_receipt(saved)
                    kept, place = kept_launch(saved, identity, configuration.revision)
                    if kept is None:
                        matched = None
                        print(add_unit.dropped_start(child.name))
        continues = kept is not None
        claim = pending_codex_claim(child)
        if live and isinstance(place, pane_reader.NotInHerdr) and (pending_fields := add_unit.read_opening(claim)):
            pane = add_unit.codex_start_pane(pending_fields)
            pending_resume = pending_fields.get("resume") or None
            if pane.runs or not pane.owned and not pending_fields.get("launch_marker") and pending_resume is None:
                if pane.place is not None and pane.place.pane != pending_fields["pane"]:
                    pending_fields["pane"] = pane.place.pane
                    write_text_atomic(claim, json.dumps(pending_fields) + "\n")
            else:
                add_unit.close_codex_start_pane(child.name, pane)
                claim.unlink()
                if pending_resume is None and kept is None:
                    print(add_unit.dropped_start(child.name))
            if claim.exists() or kept is None and pending_resume is not None and resume in (None, pending_resume):
                resume = resume or pending_resume
                kept = KeptStart("codex", Path(pending_fields["home"]), saved_profile(pending_fields, configuration.revision))
        # A conversation and a pending Codex start keep their program. The role selects it for other starts.
        requested: models_registry.ProfileFamily = (
            models_registry.conversation_family(member) if member is not None
            else "codex" if test_role and claim.exists() else "assigned")
        if kept is not None:
            requested, member = kept.family, kept.owner if kept.owner is not None else member
        profile = kept.profile if kept is not None and not kept.complete else None
        if profile is None:
            # A complete start without a process uses the present model of the role, if the role has one for its program.
            try:
                profile = showrunner_profile(child.name, owner, record, configuration, family=requested, member=member)
            except Refusal:
                if kept is None or kept.profile is None:
                    raise
                profile = kept.profile
        family = profile.settings.kind
        # A saved start with a conversation keeps its mode, as a resume does.
        conversation = resume or (identity.session_id if continues and isinstance(identity, ShowrunnerLaunch) else "")
        mode = (NO_CODE_MODE if family != "claude" else code_mode.resume_mode(None, conversation, {})
                if conversation else code_mode.start_mode("showrunner", configuration))
        if kept is not None:
            selected = kept_account(kept, starts=isinstance(place, pane_reader.NotInHerdr), resume=continues or resume is not None)
            home = kept.home
            typed_account, typed_home = cast(str, args.account), cast(str, args.config_dir)
            if typed_account not in ("", selected.label) or typed_home and Path(typed_home).expanduser() != home:
                print(f"{child.name}: the saved start continues on {selected.label}")
        elif family == "codex":
            if cast(str, args.config_dir):
                raise Refusal("a Codex showrunner uses the numbered workers account")
            target = cast(str, args.account)
            codex_account = (accounts.select_unit_codex_account(target, test_role=True)
                             if test_role else accounts.select_unit_codex_account(target))
            selected = accounts.CodexWorkersAccount(codex_account.label, codex_account.home)
            home = selected.home
        else:
            selected = account_for_launch(resume, cast(str, args.account), cast(str, args.config_dir), test_role=test_role)
            home = selected.dir
        if isinstance(identity, NewShowrunnerLaunch):
            identity = ShowrunnerLaunch(resume or "", home, datetime.now(UTC))
        elif matched is None:
            identity = replace(identity, config_dir=home, started_at=datetime.now(UTC))
        prompt_attempted = False
        opening_receipt: herdr.PromptSubmitted | None = None
        terminal = ""
        saved_recipient: object = None
        if matched is not None:
            fields = matched.fields
            if not live:
                if fields.get("family", "claude") != family:
                    raise Refusal(f"{child.name}: the pending launch uses another backend")
                if isinstance(matched, completion_receipt.OwnedReceipt):
                    matched = saved = finish_publication(matched)
                identity = ShowrunnerLaunch.from_receipt(matched)
                if identity.config_dir != home:
                    raise Refusal(f"{child.name}: unfinished launch belongs to {identity.config_dir}")
                place = codex_launch_place(identity) if family == "codex" else launch_place(identity)
            prompt_attempted = fields.get("prompt_attempted") is True
            if family == "codex" and prompt_attempted and isinstance(place, pane_reader.NotInHerdr):
                transcript = herdr.SessionTranscript(identity.config_dir, identity.session_id)
                prompt = opening_prompt(child.doc, family, bool(resume))
                receipt = add_unit.codex_opening_receipt(transcript, prompt, identity.started_at)
                if isinstance(receipt, herdr.PromptNotSubmitted):
                    raise Refusal(f"{child.name}: the saved opening is unconfirmed. {receipt.reason}")
                opening_receipt = receipt
            if isinstance(place, herdr.HerdrPlace):
                saved_recipient = fields.get("codex_opening_recipient")
                observed = herdr.Herdr(place.session).native_session(place.pane, family, 90)
                if observed != identity.session_id:
                    raise Refusal(f"{child.name}: pending backend {identity.session_id} differs from {observed}")
            if running(child.name):
                _ = ensure_staff_showrunner(child, receipt_caller, runtime_id=identity.session_id)
                print(f"{child.name} already started")
                return 0 if producer is not None else showrunners.main(["attach", child.name, caller])
            if (isinstance(place, herdr.HerdrPlace)
                    and herdr.Herdr(place.session).native_session(place.pane, family, 90) != identity.session_id):
                raise Refusal(f"session {identity.session_id} does not own {child.name}'s tab")
        if (isinstance(place, pane_reader.NotInHerdr) and family == "codex"
                and not cast(bool, args.check)):
            pending = recover_pending_codex(child, receipt_caller, resume or "", home, profile, where)
            if not isinstance(pending, pane_reader.NotInHerdr):
                pane, started_at, terminal = pending
                place = pane.place
                identity = ShowrunnerLaunch(pane.transcript.session_id, pane.transcript.config_dir, started_at)
        ending = EndingUnitTab(place.pane) if isinstance(place, herdr.HerdrPlace) else NO_ENDING_TAB
        checked(child, producer if producer is not None else caller, ending=ending, start_in=cwd, config_dir=home)
        if resume and isinstance(place, pane_reader.NotInHerdr):
            from scripts.message import sessions
            if family == "codex":
                if not isinstance(herdr.read_conversation(resume, "codex"), herdr.StoppedConversation):
                    raise Refusal(f"session {resume} has no proof that it stopped")
            else:
                match sessions.session_liveness(resume):
                    case sessions.LiveSessionProcess():
                        raise Refusal(f"session {resume} is still live")
                    case sessions.SessionLivenessUnknown(reason=reason):
                        raise Refusal(reason)
                    case sessions.SessionNotLive():
                        pass
    except (Refusal, OSError, ValueError, herdr_types.HerdrFailure) as refusal:
        print(f"add_showrunner: {refusal}", file=sys.stderr)
        return 2
    if cast(bool, args.check):
        attachment = f" and attach it to {caller}" if producer is None else " as a root showrunner"
        print(f"check: ok — would start {child.name} in {where}{attachment}")
        return 0
    owned_receipt: completion_receipt.OwnedReceipt | None = None
    recipient_fields: dict[str, object] = {}
    recorded_attempt = False

    def bind_recipient(recipient: herdr.ClaimedPromptRecipient) -> None:
        recipient_fields.update(terminal=recipient.terminal, pid=recipient.process.pid,
                                started=recipient.process.started_at, generation=recipient.generation.start_ticks)
        if saved_recipient is not None and saved_recipient != recipient_fields:
            raise Refusal(f"{child.name}: the saved Codex opening recipient changed")

    def write_receipt_fields(receipt: completion_receipt.OwnedReceipt, fields: dict[str, object]) -> None:
        owner = receipt.owner.id
        completion_receipt.write_receipt(showrunners.SHOWRUNNER_STATE_DIR / owner / "add_showrunner.json", owner, fields)

    def write_attempt(attempted: bool) -> None:
        if owned_receipt is None:
            raise Refusal(f"{child.name}: the Codex opening receipt is unavailable")
        write_receipt_fields(owned_receipt, {**owned_receipt.fields, "prompt_attempted": attempted})

    def remember_attempt() -> None:
        nonlocal recorded_attempt
        write_attempt(True)
        recorded_attempt = True

    def complete_receipt() -> None:
        """Remove the mark of an interrupted start after the opening arrives."""
        if owned_receipt is not None:
            finished = {key: value for key, value in owned_receipt.fields.items() if key != "unfinished"}
            write_receipt_fields(owned_receipt, {**finished, "prompt_attempted": True} if recorded_attempt else finished)

    def published(transcript: herdr.SessionTranscript) -> None:
        nonlocal owned_receipt
        if family == "claude":
            add_unit.prove_claude_director(transcript, profile.settings, 90, bridge=True)
        native = staff.native_id(transcript.session_id)
        existing = staff.initial_snapshot().by_current_session(native)
        if existing is None and isinstance(saved, completion_receipt.OwnedReceipt):
            retained = staff.by_id(saved.owner.id)
            if retained is not None:
                if retained.current_session != identity.session_id:
                    raise Refusal(f"{child.name}: unfinished launch owner changed")
                existing = add_unit.replace_start_session(
                    saved.owner if isinstance(saved.owner.ownership, staff.RecordedOwnership) else retained,
                    native, family, transcript.config_dir)
        owner = existing.id if existing is not None else native
        path = showrunners.SHOWRUNNER_STATE_DIR / owner / "add_showrunner.json"
        fields: dict[str, object] = {"caller": receipt_caller, "resume": resume, "started_at": identity.started_at.isoformat()}
        fields.update({"family": family, **saved_profile_fields(profile), "revision": profile.revision, "unfinished": True})
        if family == "codex":
            fields["prompt_attempted"] = prompt_attempted
            fields["codex_opening_recipient"] = recipient_fields
        fields.update({"doc": str(child.doc), "config_dir": str(transcript.config_dir),
                       "showrunner_log": child.log_binding.path.as_posix()})
        completion_receipt.write_receipt(path, owner, fields)
        if family == "codex":
            pending_codex_claim(child).unlink(missing_ok=True)
        try:
            admitted = ensure_staff_showrunner(child, receipt_caller, runtime_id=native)
            _ = staff.publish_owner(admitted, native, family, local_machine(), started_at=identity.started_at)
            if isinstance(mode, staff.CodeMode):
                _ = staff.set_code_mode(admitted.id)
        finally:
            admitted = staff.initial_snapshot().by_current_session(native)
            if admitted is not None:
                owned_receipt = finish_publication(completion_receipt.OwnedReceipt(admitted, fields))
    try:
        if isinstance(place, herdr.HerdrPlace):
            prompt = opening_prompt(child.doc, family, bool(resume))
            transcript = herdr.SessionTranscript(identity.config_dir, identity.session_id)
            if family == "codex":
                terminal = terminal or herdr.Herdr(place.session).command_terminal(place.pane)
                pane = add_unit.verify_codex_director(place, home, where, profile.settings)
                if pane.transcript != transcript:
                    raise Refusal(f"{child.name}: the Codex pane has another conversation")
                recipient = add_unit.codex_opening_recipient(pane, terminal)
                bind_recipient(recipient)
                published(transcript)
                outcome = opening_receipt or add_unit.submit_codex_director(pane, prompt, identity.started_at, 90_000,
                    may_type=not prompt_attempted, claimed_recipient=recipient, before_type=remember_attempt)
            else:
                outcome = herdr.submitted_prompt(transcript, prompt, identity.started_at)
                published(transcript)
                if outcome.state != "confirmed":
                    outcome = herdr.Herdr(place.session).submit_opening_prompt(
                        place.pane, herdr.OpeningPrompt(prompt, transcript, may_type=False), identity.started_at, 90_000)
        else:
            launch_options: ShowrunnerLaunchOptions = {"test_role": True} if test_role else {}
            if producer is not None or isinstance(parent_source, StaffParent):
                launch_options["receipt_caller"] = receipt_caller
            if (owner is not None and development_roles.is_test_kind(owner.kind)
                    and isinstance(owner.run, staff.OpenRun) and owner.current_session == identity.session_id):
                launch_options["retained_owner"] = owner
            outcome = launch(child, model, effort, resume, where, selected,
                             identity=identity, before_prompt=published, configuration=configuration, profile=profile,
                             bind_recipient=bind_recipient, before_type=remember_attempt, opening_receipt=opening_receipt,
                             continues=live and continues and family == "codex",
                             kept=kept is not None, mode=mode, **launch_options)
        if recorded_attempt and outcome.state == "not_sent":
            write_attempt(False)
        if outcome.state == "confirmed" and outcome.publication_error is None:
            complete_receipt()
    except herdr.AgentNotReady as error:
        print(f"add_showrunner: the session is not ready:\n{error.screen}", file=sys.stderr)
        return SESSION_NOT_READY
    except (Refusal, OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure) as error:
        said = cast(object, error.stderr) if isinstance(error, subprocess.CalledProcessError) else None
        detail = said.strip() if isinstance(said, str) and said.strip() else str(error)
        print(f"add_showrunner: the session did not start: {detail}", file=sys.stderr)
        return 2
    if isinstance(outcome, herdr.ClaudeTrustNotWritten):
        return SESSION_NOT_READY
    if outcome.publication_error is not None:
        print(f"add_showrunner: {child.name}: staff publication failed: {outcome.publication_error}", file=sys.stderr)
        return 1 if outcome.state == "confirmed" else SESSION_NOT_READY
    if outcome.state != "confirmed":
        print(f"add_showrunner: {child.name}: opening prompt not submitted: {outcome.reason}", file=sys.stderr)
        return SESSION_NOT_READY
    attach = herdr.attach_hint(child.name, child.name)
    print(f"started {child.name}: {attach}")
    if producer is not None:
        return 0
    retry = parent_source.retry if isinstance(parent_source, StaffParent) else f"showrunners.py attach {child.name} {caller}"
    later = f"Its session is still running: look at it with `{attach}`, then run `{retry}` once it has an update timer."
    try:
        appeared = showrunner_appeared(child.name)
    except OSError as error:
        print(f"{child.name} is not attached: {error}. {later}")
        return 1
    if not appeared:
        print(f"{child.name} has no running showrunner after {WAIT_S:g} s, so it is not attached. {later}")
        return 1
    return showrunners.main(["attach", child.name, caller])


def main(argv: list[str], *, parent: Parent = CALLER) -> int:
    def run() -> int:
        with staff.operation():
            return _main(argv, parent)
    return staff.cli_result(run)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
