"""Resume a child showrunner as a unit of its parent."""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from enum import IntEnum
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from scripts.list_stop.admission import admitted
from scripts.accounts import accounts
from scripts.herdr import herdr_types
from scripts.herdr import pane_reader, herdr, pane_launch
from scripts.lib import build_folders, main_publish
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import add_showrunner, add_unit, production_lifecycle, promote_showrunner, showrunner_parent, showrunners, staff, transfer_unit, unit_config, unit_lookup, update_registration
from scripts.production.production_doc import DEMOTED, EnrolledPaths, Production, Refusal, read_production
from scripts.agents import code_mode, pane_record, remote, stop_resume
from scripts.production.development_roles import base_kind, is_test_kind


class Step(IntEnum):
    PREPARED = 0
    DETACHED = 1
    TIMER_STOPPED = 2
    QUESTIONS_MOVED = 3
    STOPPED = 4
    CONVERTED = 5
    STARTED = 7
    PLACED = 8
    CLEANED = 9


@dataclass(frozen=True)
class Demotion:
    parent: Production
    child: Production
    marked: unit_lookup.LabeledSession
    native: promote_showrunner.Director
    worktree: Path
    branch: str
    plan: Path
    port: unit_config.AppPort | unit_config.NoAppPort = field(default_factory=unit_config.NoAppPort)
    unit_type: staff.UnitType = "direct"
    test_config_dir: Path | None = None


def record_path(parent: Production, name: str) -> Path:
    return promote_showrunner.director_record(parent, name, "demotions")


def check_units(child: Production, record: staff.StaffSnapshot) -> None:
    """Require retired staff units whose branches reached the child's merge branch."""
    rows = record.children(child.owner.id, "unit")
    live = [row.name for row in rows if not isinstance(row.worktree, staff.RemovedWorktree)]
    if live:
        raise Refusal(f"{child.name}: live units: {', '.join(live)}")
    unmerged: list[str] = []
    for row in rows:
        evidence = production_lifecycle.retirement_branches(child, row)
        unmerged.extend(branch.name for branch in evidence.branches
                        if branch.state is production_lifecycle.BranchMergeState.UNMERGED)
        unknown = (*evidence.unreadable_records, *(branch.reason for branch in evidence.branches
                   if branch.state is production_lifecycle.BranchMergeState.UNKNOWN))
        if unknown:
            reason = " ".join(". ".join(unknown).splitlines())
            print(f"anomaly: {row.name}: {reason}", file=sys.stderr)
    if unmerged:
        raise Refusal(f"{child.name}: unmerged branches: {', '.join(unmerged)}")


def live_session(session: str, record: staff.StaffSnapshot) -> unit_lookup.UnitOwner:
    """Check the exact retained conversation for resume or attach."""
    return unit_lookup.checked_conversation(session, record=record)


def child_plan(worktree: Path, plan: Path) -> Path:
    """Resolve the plan inside the child's checkout."""
    plan = plan.expanduser()
    plan = (plan if plan.is_absolute() else worktree / plan).resolve()
    try:
        _ = plan.relative_to(worktree)
    except ValueError as error:
        raise Refusal("plan must be inside the child checkout") from error
    return plan


def checked(parent: Production, name: str, plan: Path | unit_config.PlanDefault, record: staff.StaffSnapshot,
            port: unit_config.AppPort | unit_config.NoAppPort, unit_type: staff.UnitType | None = None) -> Demotion:
    try:
        row = showrunners.owner_for(name, record)
    except ValueError as error:
        raise Refusal(f"{name} is not attached to {parent.name}") from error
    if row.parent != staff.ReportsTo(parent.owner.id):
        raise Refusal(f"{name} is not attached to {parent.name}")
    child = read_production(row, record=record)
    paths = add_unit.document_paths(child)
    if isinstance(paths, EnrolledPaths):
        child = replace(child, checkout=paths.integration)
    worktree, unit_branch = child.checkout, child.merge_branch
    promotion = promote_showrunner.open_promotion(parent, row.current_session)
    observed = live_session(row.current_session, record)
    stopped = isinstance(observed, unit_lookup.ProvedAbsentUnit)
    if stopped and isinstance(promotion, promote_showrunner.OpenPromotion):
        # The failed start left the unit in its own worktree and on its own branch.
        worktree = Path(promotion.fields["worktree"])
        if worktree != child.checkout:
            unit_branch = add_unit.git(replace(child, checkout=worktree), "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        unit_type = unit_type or add_unit.saved_unit_type(promotion.fields)
    if isinstance(plan, unit_config.PlanDefault):
        saved_plan = unit_config.default_plan(worktree, child.doc)
        if not isinstance(saved_plan, unit_config.PlanFile):
            raise Refusal(f"plan default is missing; looked in {worktree / '.unit.toml'} and {child.doc}")
        plan = saved_plan.path
    plan = child_plan(worktree, plan)
    if isinstance(port, unit_config.NoAppPort):
        saved = unit_config.read(worktree, cleanup=False)
        port = unit_config.default_port(worktree, saved.port if isinstance(saved, unit_config.UnitConfig) else port)
    add_unit.require_merge_branch(parent)
    match observed:
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession() as marked):
            native = promote_showrunner.proved_director(marked, row, parent.owner)
        case unit_lookup.UnknownUnit(reason=reason):
            raise Refusal(f"{name}: {reason}")
        case unit_lookup.ProvedAbsentUnit() if isinstance(promotion, promote_showrunner.OpenPromotion):
            marked, native = promote_showrunner.saved_director(name, promotion.fields)
        case unit_lookup.ProvedAbsentUnit() | unit_lookup.ProvedLiveUnit():
            raise Refusal(f"{name}: cannot read the live pane")
    checkout = replace(child, checkout=worktree)
    relative_plan = plan.relative_to(worktree).as_posix()
    if not plan.is_file():
        raise Refusal(f"plan {relative_plan} is missing in {worktree}")
    tracked = add_unit.git(checkout, "ls-files", "--error-unmatch", "--", relative_plan, check=False)
    if (tracked.returncode == 0
            and add_unit.git(checkout, "cat-file", "-e", f"{unit_branch}:{relative_plan}", check=False).returncode != 0):
        branch = add_unit.git(checkout, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        raise Refusal(f"plan {relative_plan} is committed only on {branch}; "
                      + f"commit it on {unit_branch} or keep it untracked")
    retained = promote_showrunner.retained_director_run(row, parent.owner, native.session_id)
    if isinstance(retained, staff.OpenRun):
        children = tuple(child.id for child in record.rows if child.reports_to(row.id) and base_kind(child.kind) in ("unit", "showrunner"))
        if not staff.test_director_group(record, row, parent.owner.id, children):
            if isinstance(native, promote_showrunner.BoundCodexDirector):
                raise Refusal(f"{name}: cannot read the live pane")
            retained = staff.NoRun()
    promote_showrunner.check_director(name, marked, native, worktree, skip_path=plan, retained_run=retained, stopped=stopped)
    check_units(child, record)
    return Demotion(parent, child, marked, native, worktree, unit_branch, plan, port, unit_type or "direct")


def saved_request(parent: Production, fields: dict[str, object]) -> Demotion:
    row = staff.StaffRow.from_json(fields["source"])
    child = read_production(row)
    place = herdr.HerdrPlace(str(fields["host"]), str(fields["pane"]))
    pid = int(str(fields["pid"]))
    if fields.get("family") == "codex" and isinstance(row.home, staff.SessionHome):
        native = promote_showrunner.BoundCodexDirector(row.name, row.current_session, pid, row.home.path)
        marked = unit_lookup.LabeledSession(row.name, unit_lookup.ClaudeNotRunning(), place)
    else:
        native = unit_lookup.LiveClaude(str(fields["session"]), row.current_session, str(fields["socket"]), pid)
        marked = unit_lookup.LabeledSession(row.name, native, place)
    return Demotion(parent, child, marked, native, Path(str(fields["worktree"])), str(fields["branch"]), Path(str(fields["plan"])),
                    unit_config.parse_port_cell(str(fields.get("port", ""))),
                    add_unit.saved_unit_type(fields))


def save(path: Path, fields: dict[str, object], step: Step) -> None:
    fields["step"] = step.value
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(fields) + "\n")


def saved_step(fields: dict[str, object]) -> Step:
    value = int(str(fields["step"]))
    # Older journals used step 6 for the parent document update.
    return Step.CONVERTED if value == 6 else Step(value)


def move_questions(request: Demotion) -> None:
    identities = update_registration.QuestionStaff.read()
    child, parent = request.child, request.parent
    update_registration.migrate_questions(child, identities=identities)
    update_registration.migrate_questions(parent, identities=identities)
    paths = sorted([update_registration.outstanding_path(child), update_registration.outstanding_path(parent)])
    with update_registration.outstanding_lock(paths[0]), update_registration.outstanding_lock(paths[1]):
        source = update_registration.open_entries(child, identities)
        destination = update_registration.open_entries(parent, identities)
        keys = {(item.get("asked_by"), item["text"]) for item in destination if "question" in item}
        for item in source:
            if "question" not in item:
                continue
            moved = item.copy()
            moved["asked_by"] = child.owner.id
            key = (child.owner.id, moved["text"])
            if key not in keys:
                destination.append(moved)
                keys.add(key)
        update_registration.write_open_entries(parent, destination, identities)
        update_registration.write_open_entries(child, [item for item in source if "question" not in item], identities)


def launch(request: Demotion) -> int:
    record = staff.snapshot()
    row = record.by_id(request.child.owner.id) if is_test_kind(request.child.owner.kind) else None
    session = row.current_session if row is not None else request.native.session_id
    codex = isinstance(request.native, promote_showrunner.BoundCodexDirector)
    match live_session(session, record):
        case unit_lookup.ProvedAbsentUnit():
            flag = "--resume"
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession(claude=unit_lookup.LiveClaude())):
            flag = "--resume" if add_unit.pending_opening(request.parent, request.child.name, session) else "--attach"
        case unit_lookup.ProvedLiveUnit(owner=unit_lookup.LabeledSession() as pane) if codex and row is not None:
            native = promote_showrunner.proved_director(pane, row, request.parent.owner)
            if not isinstance(native, promote_showrunner.BoundCodexDirector):
                raise Refusal(f"{request.child.name}: cannot prove the retained Codex pane")
            flag = "--resume"
        case unit_lookup.ProvedLiveUnit():
            raise OSError("cannot prove a live Claude pane for the retained session")
        case unit_lookup.UnknownUnit(reason=reason):
            raise OSError(reason)
    plan = request.plan.relative_to(request.worktree)
    config = unit_config.read(request.worktree, cleanup=False)
    desired = (unit_config.UnitConfig(unit_config.PlanFile(plan), request.port, ())
               if isinstance(config, unit_config.ConfigMissing)
               else replace(config, plan=unit_config.PlanFile(plan), port=request.port))
    _ = unit_config.write(request.worktree, desired)
    if isinstance(request.native, promote_showrunner.BoundCodexDirector):
        account_arguments = request.native.account_arguments()
    elif request.test_config_dir is not None:
        account_arguments = ["--config-dir", str(request.test_config_dir)]
    else:
        target = accounts.account_for_group_launch("unit", resume=True)
        account_arguments = ["--config-dir", str(target.dir)]
    port = ["--port", str(request.port.number)] if isinstance(request.port, unit_config.AppPort) else []
    return add_unit.main(["--production", request.parent.name, request.child.name, str(plan),
                          "--unit-type", request.unit_type,
                          flag, session, "--cwd", str(request.worktree), *account_arguments, *port])


def restore_line(path: Path) -> str:
    code = "from pathlib import Path; from scripts.production.demote_showrunner import restore; raise SystemExit(restore(Path(" + repr(str(path)) + ")))"
    return "~/.claude/scripts/lib/py -c " + shlex.quote(code)


class PendingCodexRestore(TypedDict):
    host: str
    pane: str
    native: str


def finish_codex_restore(path: Path, pending: PendingCodexRestore) -> int:
    """Remove the journal after the retained pane proves its Codex session."""
    session = pending["native"]
    try:
        observed = herdr.Herdr(pending["host"]).native_session(pending["pane"], "codex", pane_reader.PROGRAM_TIMEOUT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure) as error:
        print(f"{session}: Codex restore pending: {error}", file=sys.stderr)
        return 1
    if observed != session:
        print(f"{session}: Codex restore pending: the pane has another session", file=sys.stderr)
        return 1
    path.unlink()
    return 0


def restore(path: Path) -> int:
    """Restore the saved showrunner role and its retained launch."""
    fields = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    source = staff.StaffRow.from_json(fields["source"])
    assert isinstance(source.parent, staff.ReportsTo) and isinstance(source.doc, staff.LiveDoc)
    children = tuple(staff.StaffId(identity) for identity in cast(list[str], fields["directors"]))
    profile_operation = cast(str, fields.get("profile_operation", ""))
    record = staff.initial_snapshot()
    current = record.by_id(source.id)
    recorded = fields.get("worktree")
    previous = (current.worktree if current is not None and isinstance(current.worktree, staff.PresentWorktree)
                else staff.PresentWorktree(remote.local_machine(), Path(recorded))
                if isinstance(recorded, str) and Path(recorded).is_absolute() else staff.WORKTREE_UNFILLED)
    paths = (previous.path,) if isinstance(previous, staff.PresentWorktree) else ()
    parent = record.by_id(source.parent.id)
    native = current.current_session if current is not None else source.current_session
    retained = (promote_showrunner.retained_director_operation(current, parent, native)
                if parent is not None else nullcontext())
    with build_folders.hold_checkout_publication(*paths), retained, staff.operation():
        if staff.initial_snapshot().by_id(source.id) != current:
            raise ValueError(f"{source.name}: the director changed before restore")
        tracked = bool(profile_operation) or is_test_kind(source.kind) and staff.test_director_group(
            staff.authority_snapshot(), source, source.parent.id, children)
        session = source.current_session
        restored = source
        berth_environment: dict[str, str] = {}
        if tracked:
            _ = staff.restore_profile_directors(profile_operation, source, children, validate_only=True)
            member = staff.authority_snapshot().by_id(source.id)
            if member is not None:
                session = member.current_session
        codex = tracked and fields.get("family") == "codex"
        if codex and "restore_pane" in fields:
            pending = cast(PendingCodexRestore, fields["restore_pane"])
            if pending["native"] != session:
                raise Refusal(f"{source.name}: the director changed before restore")
            pane = herdr.Herdr(pending["host"]).pane_row(pending["pane"])
            if not isinstance(pane, pane_reader.NoPane):
                return finish_codex_restore(path, pending)
            del fields["restore_pane"]
            save(path, fields, saved_step(fields))
        result = stop_resume.stop(session, "codex") if codex else stop_resume.stop(session)
        if not isinstance(result, (stop_resume.Stopped, stop_resume.NotRunning)):
            return 1
        if tracked:
            fields["profile_restore_started"] = True
            save(path, fields, saved_step(fields))
            restored = staff.restore_profile_directors(profile_operation, source, children)
            session = restored.current_session
            from scripts.direct import phase_reservation

            berth_environment = phase_reservation.retained_phase_environment(restored)
        else:
            _ = staff.change_director(source.id, staff.ShowrunnerRole(source.name, source.parent.id, source.doc,
                                                                     source.showrunner_log), previous=previous)
            for identity in children:
                _ = staff.move(identity, staff.ReportsTo(source.id))
        entry = pane_record.resume_launch(cast(pane_launch.PaneLaunch, fields["launch"]))
        if tracked:
            entry["session_id"] = session
        from scripts.agents import member_launch

        configured = member_launch.configured_launch(source.id, resume_family="codex" if codex else "claude")
        if codex and isinstance(restored.home, staff.SessionHome):
            label = accounts.numbered_account_label(accounts.codex_home_label(restored.home.path), "codex")
            configured = replace(configured, account=label, bound_home=restored.home.path)
        environment = {name: value for name, value in entry["environment"].items()
                       if name not in accounts.ACCOUNT_LAUNCH_VARIABLES}
        environment = code_mode.launch_environment(code_mode.live_mode(None, environment), environment)
        environment.update(accounts.configured_launch_environment(configured))
        environment.update(berth_environment)
        host = herdr.shared_session()
        outcome = herdr.launch_agent(host, source.name, entry["name"] or source.name,
                                     entry["cwd"], environment, "codex" if codex else "claude", pane_record.resume_arguments(entry),
                                     herdr.NoOpeningPrompt(), 90_000, agent=source.name, configured=configured)
        started = outcome if isinstance(outcome, herdr.nix_env.Refused) else outcome.outcome
        if isinstance(started, (herdr.nix_env.Refused, herdr.PromptNotSubmitted)):
            print(started.reason, file=sys.stderr)
            return 1
        if codex and isinstance(outcome, herdr.AgentLaunched):
            pending = PendingCodexRestore(host=host, pane=outcome.pane, native=session)
            fields["restore_pane"] = pending
            save(path, fields, saved_step(fields))
            return finish_codex_restore(path, pending)
        path.unlink()
    return 0


def finish_demotion(child: Production, parent: Production, plan: Path) -> None:
    """Remove the completed production's schedule and commit its ended document.

    `plan` is relative to the unit's worktree.
    """
    doc = child.doc
    lines = doc.read_text(encoding="utf-8").splitlines()
    if not any(line.startswith("> **Status: ended") for line in lines):
        status = DEMOTED.format(date=datetime.now(parent.zone).date().isoformat(), child=child.name,
                                parent=parent.name, plan=plan)
        for index, line in enumerate(lines):
            if line.startswith("> **Status:"):
                lines[index] = status
                break
        else:
            lines[1:1] = ["", status]
        write_text_atomic(doc, "\n".join(lines) + "\n")
    if not staff.declares_merge_checkout(lines):
        _ = add_unit.commit_paths(child, [doc], f"production({child.name}): record the completed demotion")
    update_registration.remove_updates(child.owner)


def apply(request: Demotion, path: Path, fields: dict[str, object], record: staff.StaffSnapshot) -> int:
    current = record.by_id(request.child.owner.id)
    with (build_folders.hold_checkout_publication(request.worktree),
          promote_showrunner.retained_director_operation(current, request.parent.owner, request.native.session_id)):
        return _apply_demotion(request, path, fields, record)


def _apply_demotion(request: Demotion, path: Path, fields: dict[str, object], record: staff.StaffSnapshot) -> int:
    completed = saved_step(fields)
    promotion = promote_showrunner.open_promotion(request.parent, request.native.session_id)
    if completed < Step.DETACHED:
        if isinstance(promotion, promote_showrunner.OpenPromotion):
            showrunner_parent.discard_attach(request.child.name)
        if showrunners.main(["detach", request.child.name]) != 0:
            return 1
        save(path, fields, Step.DETACHED)
    if completed < Step.TIMER_STOPPED:
        timer = f"showrunner-{request.child.owner.id}"
        try:
            _ = update_registration.notifier(["stop", timer])
        except update_registration.RegistrationFailure:
            if not isinstance(update_registration.instance(timer), update_registration.InstanceAbsent):
                raise
        save(path, fields, Step.TIMER_STOPPED)
    if completed < Step.QUESTIONS_MOVED:
        move_questions(request)
        save(path, fields, Step.QUESTIONS_MOVED)
    if completed < Step.STOPPED:
        if not promote_showrunner.stop_director(request.child.name, request.marked, request.native):
            print(f"{request.child.name}: stop is not proved; demotion remains pending", file=sys.stderr)
            return 1
        save(path, fields, Step.STOPPED)
    if completed < Step.CONVERTED:
        profile_operation = cast(str, fields.get("profile_operation", ""))
        children = tuple(staff.StaffId(identity) for identity in cast(list[str], fields["directors"]))
        if not profile_operation and (staff.test_director_group(record, request.child.owner, request.parent.owner.id, children)
                or staff.live_director_profile(record, request.child.owner, request.parent.owner.id, children)):
            profile_operation = uuid4().hex
            fields["profile_operation"] = profile_operation
            save(path, fields, Step.STOPPED)
        role = staff.UnitRole(request.child.name, request.parent.owner.id,
                              staff.PresentWorktree(remote.local_machine(), request.worktree), request.unit_type)
        _ = staff.change_director(request.child.owner.id, role,
                                  prepare=lambda: add_unit.git(replace(request.child, checkout=request.worktree),
                                                               "switch", request.branch),
                                  profile_operation=profile_operation, profile_children=children)
        save(path, fields, Step.CONVERTED)
    if completed < Step.STARTED:
        try:
            started = launch(request)
        except (OSError, ValueError, Refusal, accounts.AccountsError, herdr_types.HerdrFailure, staff.StaffRefused, staff.StaffUnreadable) as error:
            print(f"{request.child.name}: {' '.join(str(error).splitlines())}", file=sys.stderr)
            started = 1
        if started:
            print(f"{request.child.name}: unit restart failed. Restore the showrunner with: {restore_line(path)}", file=sys.stderr)
            return 1
        save(path, fields, Step.STARTED)
    if completed < Step.PLACED:
        row = staff.by_id(request.child.owner.id)
        assert row is not None
        transfer_unit.place_unit(request.child.name, transfer_unit.UnitTransfer(row, request.parent.owner, request.parent, row.name))
        save(path, fields, Step.PLACED)
    if completed < Step.CLEANED:
        finish_demotion(request.child, request.parent, request.plan.relative_to(request.worktree))
        save(path, fields, Step.CLEANED)
    if isinstance(promotion, promote_showrunner.OpenPromotion):
        # The unit runs again, so a later promotion must start from the beginning.
        promotion.path.unlink(missing_ok=True)
    path.unlink()
    print(f"{request.child.name} is now a unit of {request.parent.name}")
    return 0


def _staff_parent(name: str, record: staff.StaffSnapshot) -> str:
    children = [row for row in record.find() if row.name == name and base_kind(row.kind) == "showrunner"]
    for child in children:
        parent = record.parent_of(child)
        if parent is not None and base_kind(parent.kind) == "showrunner":
            return parent.name

    # Detach removes the parent before conversion. Use the saved source only for this same director.
    for row in children or [member for member in record.find() if member.name == name and base_kind(member.kind) == "unit"]:
        for candidate in record.find():
            if base_kind(candidate.kind) != "showrunner" or not isinstance(candidate.doc, staff.LiveDoc):
                continue
            if not children and row.parent != staff.ReportsTo(candidate.id):
                continue
            try:
                path = record_path(read_production(candidate, record), name)
            except Refusal:
                continue
            if not path.is_file():
                continue
            fields = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            source = staff.StaffRow.from_json(fields["source"])
            if source.id == row.id and source.parent == staff.ReportsTo(candidate.id):
                return candidate.name
    if children:
        raise Refusal(f"{name} has no parent showrunner.")
    raise Refusal(f"No showrunner named {name} exists in staff. Run agents status.")


def _main(args: argparse.Namespace, parent_source: add_showrunner.StaffParent,
          record: staff.StaffSnapshot) -> int:
    preview = cast(bool, args.preview)
    name = cast(str, args.child)
    staff.validate_unit_name_for_write(name)
    parent = read_production(parent_source.name, record=record)
    path = record_path(parent, name)
    plan = cast(Path | unit_config.PlanDefault, args.plan)
    raw_port = cast(int | None, args.port)
    unit_type = cast(staff.UnitType | None, args.unit_type)
    port = unit_config.NoAppPort() if raw_port is None else unit_config.AppPort(raw_port)
    fields: dict[str, object] = {}
    if path.exists():
        add_unit.require_merge_branch(parent)
        fields = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        if fields.get("profile_restore_started"):
            raise Refusal(f"{name}: restore is pending. Run {restore_line(path)}")
        if saved_step(fields) == Step.PLACED:
            source = staff.StaffRow.from_json(fields["source"])
            row = record.by_id(source.id)
            if row is None or base_kind(row.kind) != "unit" or row.parent != staff.ReportsTo(parent.owner.id):
                if not preview:
                    path.unlink()
                fields = {}
    if fields:
        saved_branch = fields.get("parent_branch", parent.merge_branch)
        if saved_branch != parent.merge_branch:
            raise Refusal(f"{parent.checkout}: the pending demotion requires branch {saved_branch}")
        request = saved_request(parent, fields)
        if ((isinstance(plan, Path) and child_plan(request.worktree, plan) != request.plan)
                or (raw_port is not None and port != request.port)
                or (unit_type is not None and unit_type != request.unit_type)):
            raise Refusal(f"{name}: the pending demotion uses {request.plan}, port {request.port}, and type {request.unit_type}")
    else:
        request = checked(parent, name, plan, record, port, unit_type)
    if (is_test_kind(request.child.owner.kind) and isinstance(request.native, unit_lookup.LiveClaude)
            and (not fields or saved_step(fields) < Step.STARTED)):
        if preview:
            target = accounts.account_for_group_launch("unit", resume=True, test_role=True, prepare=False)
            prepared = accounts.prepared_account_preview(target.label, resume=True)
            if isinstance(prepared, accounts.AccountRefused):
                raise Refusal(prepared.reason)
        else:
            target = accounts.account_for_group_launch("unit", resume=True, test_role=True)
        request = replace(request, test_config_dir=target.dir)
    port = request.port
    if preview:
        number = str(port.number) if isinstance(port, unit_config.AppPort) else "none"
        print(f"Showrunner {name}, parent {parent.name}, unit type {request.unit_type}")
        print(f"Plan {request.plan}, port {number}")
        print(f"Branch {request.branch}, worktree {request.worktree}")
        return 0
    if not fields:
        entry = pane_record.publication_for_session(request.native.session_id, record=record)
        codex = isinstance(request.native, promote_showrunner.BoundCodexDirector)
        retained: pane_launch.PaneLaunch = entry.entry if entry is not None else {
            "kind": "codex" if codex else "claude", "pane_id": request.marked.place.pane, "session_id": request.native.session_id,
            "cwd": str(request.worktree), "name": request.native.name, "model": "", "remote_control": False,
            "environment": {}, "flags_read": False, "written_at": datetime.now(UTC).isoformat(),
        }
        fields = {"source": request.child.owner.to_json(), "session": request.native.name,
                  **({"socket": request.native.socket} if isinstance(request.native, unit_lookup.LiveClaude) else {"family": "codex"}),
                  "pid": request.native.pid, "host": request.marked.place.session, "pane": request.marked.place.pane,
                  "worktree": str(request.worktree), "branch": request.branch, "plan": str(request.plan), "port": str(port.number) if isinstance(port, unit_config.AppPort) else "",
                  "unit_type": request.unit_type, "parent_branch": parent.merge_branch,
                  "launch": retained, "directors": [row.id for row in record.rows
                      if row.parent == staff.ReportsTo(request.child.owner.id) and base_kind(row.kind) in {"unit", "showrunner"}]}
        save(path, fields, Step.PREPARED)
    try:
        return apply(request, path, fields, record)
    except main_publish.Refusal as error:
        detail = " ".join(str(error).splitlines())
        raise Refusal(f"Cannot publish to origin/main: {detail}. Retry with\n{parent_source.retry}") from error


@admitted
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agents demote", description=__doc__)
    _ = parser.add_argument("child", metavar="SHOWRUNNER")
    _ = parser.add_argument("--plan", default=unit_config.PlanDefault(), type=Path, metavar="PATH")
    _ = parser.add_argument("--dry-run", dest="preview", action="store_true")
    _ = parser.add_argument("--port", type=int, metavar="N")
    _ = parser.add_argument("--unit-type", choices=staff.UNIT_TYPES)
    args = parser.parse_args(argv)
    preview = cast(bool, args.preview)

    def run() -> int:
        with (nullcontext() if preview else herdr.reboot_lock(),
              nullcontext() if preview else staff.operation()):
            try:
                record = staff.snapshot()
                parent = add_showrunner.StaffParent(_staff_parent(cast(str, args.child), record),
                                                    shlex.join(["agents", "demote", *argv]))
                return _main(args, parent, record)
            except (Refusal, unit_config.ConfigRefused) as error:
                print(f"agents demote: {error}", file=sys.stderr)
                return 2
            except (OSError, ValueError, accounts.AccountsError, update_registration.RegistrationFailure, herdr_types.HerdrFailure) as error:
                print(f"agents demote: {' '.join(str(error).splitlines())}", file=sys.stderr)
                return 1
    return staff.cli_result(run)
