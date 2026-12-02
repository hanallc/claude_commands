#!/usr/bin/env python3
"""Start a lower production's showrunner in a named herdr session, attached to this showrunner's production.

Usage: add_showrunner.py --production <child staff name> [--model <id> --effort <level>]
                         [--doc <path> [--log <relative path>]] [--resume <session id> --cwd <dir> [--account <label> | --config-dir <dir>]] [--code-mode] [--check]

The parent showrunner runs it. The session is named for the child's staff name and starts in the child's
checkout with `/showrunner:produce <doc>`, or `/showrunner:produce <doc> resume` with --resume. It
carries no unit mark. New and resumed sessions use the configured showrunners account. Once the child's showrunner runs, with an update
timer addressed to a live session, the child is attached to the caller's production. --check runs
every refusal and starts nothing.
The launch writes folder trust in the selected account before Claude starts.

Exit 0 when the child is attached, or --check found nothing in the way; 1 when the prompt was sent
but the showrunner did not appear or attach (the session is left running); 2 on a refusal;
3 (SESSION_NOT_READY) when the session is open but its opening prompt was not proven submitted.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass


import argparse
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from scripts.production import completion_receipt, session_staff, staff
from scripts.herdr import herdr_types
from scripts.lib import models_registry
from scripts.agents import code_mode
from scripts.agents.remote import local_machine
from scripts.production.staff_sources import ensure_staff_showrunner as ensure_staff_showrunner

from scripts.production import showrunners
from scripts.production import showrunner_tree
from scripts.production.production_doc import DefaultShowrunnerLog, LegacyProduction, Production, ProductionDocument, Refusal, read_new_production, read_production
from scripts.herdr import herdr, pane_launch

if TYPE_CHECKING:
    from scripts.accounts.accounts import ClaudeLaunchAccount

WAIT_S = float(os.environ.get("ADD_SHOWRUNNER_WAIT_S") or 180)
# The session registry has no notification interface; callers may choose its retry interval.
POLL_S = float(os.environ.get("ADD_SHOWRUNNER_POLL_S") or 2.0)
SESSION_DID_NOT_START = 2
SESSION_NOT_READY = 3


@dataclass(frozen=True)
class EndingUnitTab:
    """The unit's tab that closes before the child's showrunner starts."""

    pane_id: str


@dataclass(frozen=True)
class NoEndingTab:
    """Every open tab remains in place when the child's showrunner starts."""


EndingTab = EndingUnitTab | NoEndingTab
NO_ENDING_TAB = NoEndingTab()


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


def launch_place(identity: ShowrunnerLaunch) -> herdr.HerdrPlace | herdr.NotInHerdr:
    from scripts.message import sessions

    observed = sessions.session_liveness(identity.session_id)
    if isinstance(observed, sessions.SessionLivenessUnknown):
        raise Refusal(f"cannot locate session {identity.session_id}: {observed.reason}")
    if isinstance(observed, sessions.SessionNotLive):
        return herdr.NotInHerdr()
    place = herdr.process_placement(observed.pid)
    if isinstance(place, herdr.UnprovedHerdrPlacement):
        raise Refusal(place.reason)
    if isinstance(place, herdr.NotInHerdr):
        raise Refusal(f"session {identity.session_id} runs outside herdr")
    return place


def running(production_name: str) -> bool:
    """Whether the production's showrunner runs now: it has an update timer and that timer's session is live.

    A timer alone is not a running showrunner: it outlives a session that ended, which --resume restarts.
    Raises OSError when the session records cannot say.
    """
    return bool(showrunners.current_address(production_name))


def checked(child: ProductionDocument, caller: str, ending: EndingTab = NO_ENDING_TAB, start_in: Path | None = None, *, config_dir: Path) -> None:
    """Check whether `child` can start; raise Refusal naming what is in the way.

    `ending` identifies the unit's tab that closes before launch, or says no tab ends.
    """
    del start_in, config_dir

    if not caller:
        raise Refusal(f"this session runs no production, so it has nothing to attach {child.name} to")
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
    """Find the showrunner's native pane or retained shell after the ending pane closes."""
    shared = herdr.shared_session()
    if not any(session["name"] == shared for session in herdr.live_sessions()):
        return False
    client = herdr.Herdr(shared)
    record = staff.initial_snapshot()
    entries = pane_launch.read(pane_launch.record_directory() / f"{shared}.json")
    references = pane_launch.named_references(name, record, entries)
    return any(not isinstance(ending, EndingUnitTab) or pane["pane_id"] != ending.pane_id
               for reference in references
               if isinstance(reference, pane_launch.NativeLaunchReference)
               or (owner := record.by_id(reference.id)) is not None and owner.kind == "showrunner"
               for pane in pane_launch.reference_panes(reference, record, client, entries))


def account_directory(selected: ClaudeLaunchAccount) -> Path:
    return selected.dir


def account_for_launch(child: ProductionDocument, resume: str | None, target: str = "", config_dir: str = "") -> ClaudeLaunchAccount:
    """Every launch uses the configured showrunners account, including resumes."""
    _ = child
    from scripts.accounts import accounts
    try:
        return accounts.account_for_group_launch("showrunner", resume=bool(resume),
                                                 target=target, config_dir=config_dir)
    except accounts.AccountsError as error:
        raise Refusal(str(error)) from error


def opening_prompt(doc: Path, *, resuming: bool) -> str:
    return f"/showrunner:produce {doc}" + (" resume" if resuming else "")


def launch(child: ProductionDocument, model: str, effort: str, resume: str | None, cwd: Path, selected: ClaudeLaunchAccount,
           *, identity: ShowrunnerLaunch | NewShowrunnerLaunch = NEW_SHOWRUNNER_LAUNCH,
           before_prompt: Callable[[herdr.SessionTranscript], object] | None = None,
           configuration: models_registry.LaunchModelConfiguration | None = None,
           enable_code_mode: bool = False) -> herdr.PromptSubmitOutcome:
    """Start once and prove the opening prompt reached this showrunner's transcript."""
    from scripts.agents import stop_resume
    from scripts.message import sessions
    from scripts.whoami.account import named_account_environment

    session_id = identity.session_id if isinstance(identity, ShowrunnerLaunch) else resume or ""
    transcript = herdr.SessionTranscript(selected.dir, session_id)
    resuming = bool(resume) or (isinstance(identity, ShowrunnerLaunch)
        and sessions.latest_transcript(transcript.session_id, transcript.config_dir / "projects") is not None)
    if not resuming:
        transcript = herdr.SessionTranscript(selected.dir, "")
    prompt = opening_prompt(child.doc, resuming=resuming)
    arguments = ["--model", model, "--effort", effort]
    if resuming:
        arguments.extend(["--resume", session_id])
    from scripts.agents.launch_names import LaunchNames

    name = LaunchNames.read().name(session_id, child.name)
    configuration = models_registry.optional_launch_snapshot() if configuration is None else configuration
    mode = (staff.CodeMode() if enable_code_mode else
            child.owner.code_mode if isinstance(child, Production) else staff.NoCodeMode())
    form = code_mode.launch_form(mode, name, name_first=False)
    arguments.extend([*form.arguments,
                      *models_registry.compact_window_arguments("showrunner", configuration=configuration),
                      "--settings", '{"disableAgentView": true}'])
    environment = {"ENABLE_TOOL_SEARCH": "true", **form.environment}
    environment.update(named_account_environment(selected.dir))

    def publish(observed: herdr.SessionTranscript) -> None:
        row = ensure_staff_showrunner(child, runtime_id=observed.session_id)
        if enable_code_mode:
            _ = staff.set_code_mode(row.id)

    record = staff.initial_snapshot()
    opening = stop_resume.resumed_director_opening(mode, record, cwd, herdr.OpeningPrompt(
        prompt, transcript, before_prompt if before_prompt is not None else publish), transcript)
    takeover = resuming and isinstance(opening.transcript, herdr.SessionTranscript) and not opening.transcript.session_id
    if takeover:
        arguments = [*code_mode.fresh_arguments(arguments), *form.arguments]
    host = herdr.shared_session()
    _ = herdr.start_server(host, 90_000)
    launched = herdr.launch_agent(host, child.name, name, str(cwd),
        configuration.environment(environment), kind="claude", agent=name, agent_arguments=arguments,
        opening=opening, timeout_ms=90_000)
    if isinstance(launched, herdr.nix_env.Refused):
        raise herdr_types.HerdrFailure(launched.reason)
    if takeover:
        stop_resume.confirm_resumed_director_opening(record, session_id, launched)
    outcome = launched.outcome
    return (outcome if isinstance(outcome, (herdr.PromptSubmitted, herdr.PromptNotSubmitted))
            else herdr.PromptNotSubmitted("launcher supplied no submit proof"))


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



def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Start a lower production's showrunner in herdr and attach it.")
    _ = parser.add_argument("--production", required=True)
    _ = parser.add_argument("--doc", type=Path, help="the production doc; needed only when the showrunner has no staff row yet")
    _ = parser.add_argument("--log", type=Path, help="the log path relative to the showrunner checkout")
    _ = parser.add_argument("--model", default="", help="override the showrunner model")
    _ = parser.add_argument("--effort", default="", help="override the showrunner effort")
    _ = parser.add_argument("--resume", help="the session id to resume; needs --cwd")
    _ = parser.add_argument("--account", default="", help="with --resume: retained or selected account")
    _ = parser.add_argument("--config-dir", default="", help="with --resume: retained config directory")
    _ = parser.add_argument("--cwd", type=Path, help="with --resume: the directory that session ran in")
    _ = parser.add_argument("--code-mode", action="store_true",
                            help="start and resume this showrunner in Code Mode without Remote Control")
    _ = parser.add_argument("--check", action="store_true", help="run every refusal and start nothing")
    args = parser.parse_args(argv)
    enable_code_mode = cast(bool, args.code_mode)
    resume = cast(str | None, args.resume)
    cwd = cast(Path | None, args.cwd)
    if (resume is None) != (cwd is None):
        parser.error("--resume and --cwd go together")
    model, effort = cast(str, args.model), cast(str, args.effort)
    if bool(model) != bool(effort):
        parser.error("--model and --effort go together")
    caller = showrunners.own_name()
    try:
        configuration = models_registry.optional_launch_snapshot() if model else models_registry.launch_snapshot()
        if not model:
            default = models_registry.launch_settings("production", "showrunner", "claude", configuration=configuration)
            model, effort = default.model, default.effort
        record = staff.initial_snapshot()
        name = cast(str, args.production)
        doc = cast(Path | None, args.doc)
        log = cast(Path | None, args.log)
        binding = staff.ShowrunnerLog(log) if log is not None else DefaultShowrunnerLog.NEW_PRODUCTION
        existing = any(row.kind == "showrunner" and (row.name == name or row.id == name) for row in record.rows)
        child = read_new_production(doc, name, log=binding) if doc and not existing else read_production(name, record=record)
        if existing and isinstance(binding, staff.ShowrunnerLog) and child.log_binding != binding:
            raise Refusal(f"{child.name}: --log differs from the staff record")
        if not existing:
            from scripts.production.production_lifecycle import require_new_document

            require_new_document(child)
        where = (cwd if cwd is not None and isinstance(child.enrolled_main, LegacyProduction)
                 else session_staff.production_session_directory(child.doc))
        selected = account_for_launch(child, resume, cast(str, args.account), cast(str, args.config_dir))
        identity = ShowrunnerLaunch(resume or "", selected.dir, datetime.now(UTC))
        place: herdr.HerdrPlace | herdr.NotInHerdr = herdr.NotInHerdr()
        owner = record.by_doc(local_machine(), child.doc)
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
        if isinstance(saved, (completion_receipt.OwnedReceipt, completion_receipt.UnpublishedReceipt)) and not cast(bool, args.check):
            fields = saved.fields
            if isinstance(saved, completion_receipt.UnpublishedReceipt) and isinstance(fields.get("showrunner_log"), str):
                retained_log = staff.ShowrunnerLog(Path(cast(str, fields["showrunner_log"])))
                if isinstance(binding, staff.ShowrunnerLog) and binding != retained_log:
                    raise Refusal(f"{child.name}: --log differs from the pending launch")
                child = read_new_production(child.doc, child.name, log=retained_log)
            matches = (fields.get("doc") == str(child.doc) if isinstance(saved, completion_receipt.UnpublishedReceipt)
                       else saved.owner.kind == "showrunner" and isinstance(saved.owner.doc, (staff.LiveDoc, staff.WrappedDoc))
                       and saved.owner.doc.path == child.doc)
            if matches and fields.get("caller") == caller and fields.get("resume") == resume:
                if isinstance(saved, completion_receipt.OwnedReceipt):
                    saved = finish_publication(saved)
                identity = ShowrunnerLaunch.from_receipt(saved)
                if identity.config_dir != selected.dir:
                    raise Refusal(f"{child.name}: unfinished launch belongs to {identity.config_dir}")
                place = launch_place(identity)
                if isinstance(place, herdr.HerdrPlace):
                    observed = herdr.Herdr(place.session).native_session(place.pane, "claude", 90)
                    if observed != identity.session_id:
                        raise Refusal(f"{child.name}: pending backend {identity.session_id} differs from {observed}")
                if running(child.name):
                    _ = ensure_staff_showrunner(child, caller, runtime_id=identity.session_id)
                    print(f"{child.name} already started")
                    return showrunners.main(["attach", child.name, caller])
                if (isinstance(place, herdr.HerdrPlace)
                        and herdr.Herdr(place.session).native_session(place.pane, "claude", 90) != identity.session_id):
                    raise Refusal(f"session {identity.session_id} does not own {child.name}'s tab")
        ending = EndingUnitTab(place.pane) if isinstance(place, herdr.HerdrPlace) else NO_ENDING_TAB
        checked(child, caller, ending=ending, start_in=cwd, config_dir=account_directory(selected))
        if resume and isinstance(place, herdr.NotInHerdr):
            from scripts.message import sessions
            match sessions.session_liveness(resume):
                case sessions.LiveSessionProcess():
                    raise Refusal(f"session {resume} is still live")
                case sessions.SessionLivenessUnknown(reason=reason):
                    raise Refusal(reason)
                case sessions.SessionNotLive():
                    pass
    except (Refusal, OSError, ValueError, herdr_types.HerdrFailure) as refusal:
        print(f"add_showrunner: {refusal}", file=sys.stderr)
        return SESSION_DID_NOT_START
    if cast(bool, args.check):
        print(f"check: ok — would start {child.name} in {where} and attach it to {caller}")
        return 0
    def published(transcript: herdr.SessionTranscript) -> None:
        native = staff.native_id(transcript.session_id)
        existing = staff.initial_snapshot().by_current_session(native)
        if existing is None and isinstance(saved, completion_receipt.OwnedReceipt):
            retained = staff.by_id(saved.owner.id)
            if retained is not None:
                if retained.current_session != identity.session_id:
                    raise Refusal(f"{child.name}: unfinished launch owner changed")
                existing = staff.update_current_session(retained.current_session, native)
        owner = existing.id if existing is not None else native
        path = showrunners.SHOWRUNNER_STATE_DIR / owner / "add_showrunner.json"
        fields: dict[str, object] = {"caller": caller, "resume": resume, "started_at": identity.started_at.isoformat()}
        fields.update({"doc": str(child.doc), "config_dir": str(transcript.config_dir),
                       "showrunner_log": child.log_binding.path.as_posix()})
        completion_receipt.write_receipt(path, owner, fields)
        try:
            row = ensure_staff_showrunner(child, caller, runtime_id=native)
            if enable_code_mode:
                _ = staff.set_code_mode(row.id)
        finally:
            admitted = staff.initial_snapshot().by_current_session(native)
            if admitted is not None:
                _ = finish_publication(completion_receipt.OwnedReceipt(admitted, fields))
    try:
        if isinstance(place, herdr.HerdrPlace):
            prompt = opening_prompt(child.doc, resuming=bool(resume))
            transcript = herdr.SessionTranscript(identity.config_dir, identity.session_id)
            outcome = herdr.submitted_prompt(transcript, prompt, identity.started_at)
            published(transcript)
            if outcome.state != "confirmed":
                outcome = herdr.Herdr(place.session).submit_opening_prompt(
                    place.pane, herdr.OpeningPrompt(prompt, transcript, may_type=False), identity.started_at, 90_000)
        else:
            with herdr.caller_reports_code_mode_refusal():
                outcome = launch(child, model, effort, resume, where, selected,
                                 identity=identity, before_prompt=published, configuration=configuration,
                                 enable_code_mode=enable_code_mode)
            if isinstance(outcome, herdr.ClaudeCodeModeNotPrepared):
                raise code_mode.CodeModeRefused(outcome.reason)
    except herdr.AgentNotReady as error:
        print(f"add_showrunner: the session is not ready:\n{error.screen}", file=sys.stderr)
        return SESSION_NOT_READY
    except (OSError, subprocess.SubprocessError, herdr_types.HerdrFailure) as error:
        said = cast(object, error.stderr) if isinstance(error, subprocess.CalledProcessError) else None
        detail = said.strip() if isinstance(said, str) and said.strip() else str(error)
        print(f"add_showrunner: the session did not start: {detail}", file=sys.stderr)
        return SESSION_DID_NOT_START
    if isinstance(outcome, herdr.ClaudeTrustNotWritten):
        return SESSION_DID_NOT_START
    if outcome.publication_error is not None:
        print(f"add_showrunner: {child.name}: staff publication failed: {outcome.publication_error}", file=sys.stderr)
        return 1 if outcome.state == "confirmed" else SESSION_NOT_READY
    if outcome.state != "confirmed":
        print(f"add_showrunner: {child.name}: opening prompt not submitted: {outcome.reason}", file=sys.stderr)
        return SESSION_NOT_READY
    attach = herdr.attach_hint(child.name, child.name)
    print(f"started {child.name}: {attach}")
    later = (f"Its session is still running: look at it with `{attach}`, then run "
             + f"`showrunners.py attach {child.name} {caller}` once it has an update timer.")
    try:
        appeared = showrunner_appeared(child.name)
    except OSError as error:
        print(f"{child.name} is not attached: {error}. {later}")
        return 1
    if not appeared:
        print(f"{child.name} has no running showrunner after {WAIT_S:g} s, so it is not attached. {later}")
        return 1
    # A resumed child keeps the parent recorded for its stable staff id.
    if showrunner_tree.parent_of(child.name) == caller:
        print(f"{child.name} already reports to {caller}")
        return 0
    return showrunners.main(["attach", child.name, caller])


def main(argv: list[str]) -> int:
    def run() -> int:
        with staff.operation():
            return _main(argv)
    return staff.cli_result(run)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
