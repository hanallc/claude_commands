#!/usr/bin/env python3
"""Promote a unit director and restore its retained workers under the same staff id.

The parent showrunner runs this command after the unit commits the child production document.
The shared stop keeps conversations and worker rows for restore.
The configured showrunner account resumes the director as the child's showrunner.
The completion receipt follows worker restore.
Use --check to inspect the promotion without stopping sessions.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass


import argparse
import json
import shlex
import subprocess
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, cast


from scripts.production import add_unit, completion_receipt, production_doc, session_staff, staff, staff_sources, unit_config, worker
from scripts.herdr import herdr_types
from scripts.agents import remote, stop_resume
from scripts.agents import worker_lifecycle

from scripts.lib.atomic_file import write_text_atomic

from scripts.production import add_showrunner
from scripts.production import showrunners
from scripts.production import unit_effort
from scripts.production import unit_lookup
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.message import sessions
from scripts.lib import build_folders, models_registry, registry_rows, unit_runs
from scripts.herdr import pane_reader, herdr, pane_launch
from scripts.production.session_pane import HerdrFailure, read_place
from scripts.production.production_doc import Production, ProductionDocument, Refusal, read_new_production, read_production


class ProductionDocumentDefault(NamedTuple):
    """The request needs the unit's production document."""


class CheckAllFiles(NamedTuple):
    """The worktree check includes every file."""


CHECK_ALL_FILES = CheckAllFiles()
NO_RETAINED_RUN = staff.NoRun()


def retained_director_run(row: staff.StaffRow, parent: staff.StaffRow, native: str) -> staff.OpenRun | staff.NoRun:
    """Allow a test director to keep its bound run through a role change."""
    if (not (is_test_kind(row.kind) and is_test_kind(parent.kind))
            or row.current_session != native or not isinstance(row.run, staff.OpenRun)):
        return staff.NoRun()
    from scripts.direct import phase_reservation

    if phase_reservation.retained_phase_home(row) is None:
        return staff.NoRun()
    owner = row.ownership
    if (not isinstance(owner, staff.RecordedOwnership) or owner.fenced
            or staff.worktree_host(owner.host) != staff.worktree_host(remote.local_machine())):
        raise Refusal(f"{row.name}: the bound director has no current native owner here")
    return row.run


@contextmanager
def retained_director_operation(row: staff.StaffRow | None, parent: staff.StaffRow, native: str) -> Generator[None]:
    """Hold the proved owner of a bound run during a role change."""
    if row is None or not isinstance(retained_director_run(row, parent, row.current_session), staff.OpenRun):
        yield
        return
    with staff.row_operation(str(row.id)):
        current = staff.authority_snapshot().by_id(row.id)
        if (current is None or (current.name, current.parent, current.kind, current.run, current.ownership)
                != (row.name, row.parent, row.kind, row.run, row.ownership)
                or not isinstance(retained_director_run(current, parent, native), staff.OpenRun)):
            raise Refusal(f"{row.name}: the bound director changed before the role change")
        yield


class BoundCodexDirector(NamedTuple):
    name: str
    session_id: str
    pid: int
    home: Path

    def account_arguments(self) -> list[str]:
        from scripts.accounts import accounts

        return ["--account", accounts.codex_home_label(self.home)]


type Director = unit_lookup.LiveClaude | BoundCodexDirector


def proved_director(marked: unit_lookup.LabeledSession, row: staff.StaffRow, parent: staff.StaffRow) -> Director:
    """Use the base Claude evidence or the bound test director's Codex evidence."""
    if isinstance(marked.claude, unit_lookup.LiveClaude):
        return marked.claude
    if (isinstance(marked.process, session_staff.ProvedCodexPaneProcess)
            and isinstance(marked.identity, unit_lookup.LiveSession)
            and isinstance(row.ownership, staff.RecordedOwnership) and row.ownership.family == "codex"
            and isinstance(retained_director_run(row, parent, marked.identity.id), staff.OpenRun)
            and isinstance(row.home, staff.SessionHome)):
        return BoundCodexDirector(row.name, marked.identity.id, marked.process.pid, row.home.path)
    raise Refusal(f"{row.name}: cannot read the live pane")


class Promotion(NamedTuple):
    # The unit name comes from its staff row.
    unit: str
    parent: Production
    child: ProductionDocument
    marked: unit_lookup.LabeledSession
    native: Director
    worktree: Path
    unit_type: staff.UnitType = "direct"
    test_config_dir: Path | None = None


def _git(where: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(where), *arguments], capture_output=True, text=True, check=False)


def _session_status(pid: int) -> str:
    """The session record's `status`: `busy` while a turn runs."""
    record = sessions.read_session(unit_lookup.sessions_dir() / f"{pid}.json")
    if isinstance(record, sessions.UnreadableSessionRecord):
        raise Refusal("cannot read the unit's session record")
    return record.get("status", "")


def _quiet(unit: str, marked: unit_lookup.LabeledSession, native: Director) -> None:
    """Require an idle director with no draft."""
    if isinstance(native, BoundCodexDirector):
        try:
            ready = herdr.Herdr(marked.place.session).prompt_input_state(marked.place.pane)
        except (OSError, HerdrFailure) as error:
            raise Refusal(f"cannot read {unit}'s pane: {error}") from error
        if not isinstance(ready, herdr.PromptInputReady) or not ready.idle:
            raise Refusal(f"{unit}'s pane: Codex does not have an idle, empty input")
        return
    if _session_status(native.pid) == "busy":
        raise Refusal(f"{unit} is mid-turn; promote it once its turn ends")
    try:
        shown = read_place(marked.place, ansi=True)
    except (OSError, HerdrFailure) as error:
        raise Refusal(f"cannot read {unit}'s pane: {error}") from error
    verdict = unit_effort.verdict(shown)
    if isinstance(verdict, unit_effort.Skipped):
        raise Refusal(f"{unit}'s pane: {verdict.reason}")


def _settled(unit: str, native: Director, worktree: Path, *,
             skip_path: Path | CheckAllFiles = CHECK_ALL_FILES,
             retained_run: staff.OpenRun | staff.NoRun = NO_RETAINED_RUN) -> None:
    """Require settled work and preserve a bound test run."""
    opened = unit_runs.open_run(native.session_id)
    if opened is not None and (not isinstance(retained_run, staff.OpenRun) or opened != retained_run.path):
        raise Refusal(f"{unit} has a /unit:direct run open, and its workers with it; the run finishes first")
    paths = ["--", ".", f":(top,exclude,literal){skip_path.relative_to(worktree).as_posix()}"] if isinstance(skip_path, Path) else []
    status = _git(worktree, "--no-optional-locks", "status", "--porcelain", *paths)
    if status.returncode != 0:
        raise Refusal(f"cannot read {unit}'s worktree {worktree}: {status.stderr.strip()}")
    if status.stdout.strip():
        raise Refusal(f"{unit}'s worktree {worktree} has uncommitted work; it checkpoints first")


def check_director(name: str, marked: unit_lookup.LabeledSession, native: Director,
                   worktree: Path, *, skip_path: Path | CheckAllFiles = CHECK_ALL_FILES,
                   retained_run: staff.OpenRun | staff.NoRun = NO_RETAINED_RUN) -> None:
    """Require an idle director and no uncommitted work outside the skipped path."""
    _quiet(name, marked, native)
    _settled(name, native, worktree, skip_path=skip_path, retained_run=retained_run)


def checked(name: str, child_name: str, doc: Path, *,
            record: staff.StaffSnapshot | None = None,
            parent_source: add_showrunner.Parent = add_showrunner.CALLER, preview: bool = False,
            log: production_doc.ProductionLog = production_doc.DefaultShowrunnerLog.NEW_PRODUCTION) -> Promotion:
    """Everything the promotion needs. Raises Refusal naming what is in the way."""
    parent_name = parent_source.name if isinstance(parent_source, add_showrunner.StaffParent) else showrunners.own_name()
    if not parent_name:
        raise Refusal("this session runs no production, so it has no unit to promote")
    record = staff.snapshot() if record is None else record
    parent = read_production(parent_name, record=record)
    pending = promotion_record(parent, name)
    if pending.exists():
        fields = cast(dict[str, str], json.loads(pending.read_text(encoding="utf-8")))
        saved_log = fields.get("showrunner_log")
        if saved_log:
            retained_log = staff.ShowrunnerLog(Path(saved_log))
            if isinstance(log, staff.ShowrunnerLog) and log != retained_log:
                raise Refusal(f"{name}: --log differs from the pending promotion")
            log = retained_log
        child = read_new_production(doc, child_name, log=log)
        if Path(fields["child_doc"]).resolve() != child.doc.expanduser().resolve():
            raise Refusal(f"{name} has an unfinished promotion to {fields['child_doc']}")
        owner = record.by_current_session(fields["session_id"])
        if owner is None:
            raise Refusal(f"{name}: no staff row for the saved promotion session")
        if (base_kind(owner.kind) == "showrunner" and isinstance(owner.worktree, staff.WorktreeUnfilled)
                and owner.doc == staff.LiveDoc(remote.local_machine(), child.doc.expanduser().resolve())):
            # Promotion clears the location before child registration publishes it.
            worktree = Path(fields["worktree"])
        else:
            location = unit_lookup.local_worktree(staff_sources.MemberFound(owner))
            if not isinstance(location, staff.PresentWorktree):
                raise Refusal(f"{name}: staff worktree is removed")
            worktree = location.path
        place = herdr.HerdrPlace(fields["session"], fields["pane"])
        if fields.get("family") == "codex":
            native = BoundCodexDirector(name, fields["session_id"], int(fields["pid"]), Path(fields["target"]))
            marked = unit_lookup.LabeledSession(name, unit_lookup.ClaudeNotRunning(), place)
        else:
            native = unit_lookup.LiveClaude(fields["session"], fields["session_id"], fields["socket"], int(fields["pid"]))
            marked = unit_lookup.LabeledSession(name, native, place)
        # Older journals can name the live account for a test director.
        test_config_dir = (showrunner_account_directory(test_role=True, preview=preview)
                           if isinstance(native, unit_lookup.LiveClaude) and is_test_kind(owner.kind) else None)
        return Promotion(name, parent, child, marked, native, worktree, add_unit.saved_unit_type(fields), test_config_dir)
    from scripts.production.production_lifecycle import require_new_document

    child = read_new_production(doc, child_name, log=log)
    require_new_document(child)
    try:
        selected = staff_sources.member(staff_sources.UnitMember(parent.name, name), record)
        if isinstance(selected, staff_sources.NoSuchMember):
            raise Refusal(f"{name} has no staff row under {parent.name}")
        location = unit_lookup.local_worktree(selected)
        if not isinstance(location, staff.PresentWorktree):
            raise Refusal(f"{name} is retired")
        worktree = location.path
        marked = unit_lookup.labeled_session(parent.name, name)
    except (OSError, UnicodeError) as error:
        raise Refusal(str(error)) from error
    if marked is None:
        raise Refusal(f"{name} has no live session under {parent.name}")
    try:
        native = proved_director(marked, selected.row, parent.owner)
    except Refusal:
        if not is_test_kind(selected.row.kind):
            raise Refusal(f"{name} has no live session under {parent.name}") from None
        raise
    check_director(name, marked, native, worktree,
                   retained_run=retained_director_run(selected.row, parent.owner, native.session_id))
    # Only the unit's herdr tab will end before the same-named destination starts.
    test_role = is_test_kind(selected.row.kind)
    directory = native.home if isinstance(native, BoundCodexDirector) else showrunner_account_directory(test_role=test_role, preview=preview)
    ending = add_showrunner.EndingUnitTab(marked.place.pane)
    _ = add_showrunner.checked(child, parent.name, ending=ending, start_in=worktree, config_dir=directory)
    assert isinstance(selected.row.unit_type, staff.UnitDetails)
    return Promotion(name, parent, child, marked, native, worktree, selected.row.unit_type.value,
                     directory if test_role and isinstance(native, unit_lookup.LiveClaude) else None)


def promotion_record(parent: Production, unit: str) -> Path:
    return director_record(parent, unit, "promotions")


def director_record(parent: Production, name: str, operation: str) -> Path:
    """Locate a director transition record in the parent's Git directory."""
    path = _git(parent.checkout, "rev-parse", "--git-path", f"{operation}/{name}.json")
    if path.returncode:
        raise Refusal(f"cannot find the director record: {path.stderr.strip()}")
    record = Path(path.stdout.strip())
    return record if record.is_absolute() else parent.checkout / record


def save_promotion(promotion: Promotion, target: Path) -> None:
    """Keep the conversation and destination before ending the unit."""
    path = promotion_record(promotion.parent, promotion.unit)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps({
        "unit": promotion.unit, "child_doc": str(promotion.child.doc), "target": str(target),
        "showrunner_log": promotion.child.log_binding.path.as_posix(),
        "session_id": promotion.native.session_id, "session": promotion.marked.place.session,
        "pane": promotion.marked.place.pane,
        **({"family": "codex"} if isinstance(promotion.native, BoundCodexDirector) else {"socket": promotion.native.socket}),
        "pid": str(promotion.native.pid),
        "worktree": str(promotion.worktree),
        "unit_type": promotion.unit_type,
        "launched_at": datetime.now(UTC).isoformat(),
    }) + "\n")


def finish_child(promotion: Promotion, target: Path, pending: Path, pid: int, *, prefix: str = "promote_showrunner") -> int:
    """Finish our saved conversation in its child tab, without launching it again."""
    place = pane_reader.process_placement(pid)
    if isinstance(place, pane_reader.UnprovedHerdrPlacement):
        raise Refusal(place.reason)
    if (isinstance(place, pane_reader.NotInHerdr)
            or herdr.Herdr(place.session).native_session(place.pane, "claude", pane_reader.PROGRAM_TIMEOUT_SECONDS)
            != promotion.native.session_id):
        raise Refusal(f"session {promotion.native.session_id} runs outside {promotion.child.name}'s tab")
    fields = cast(dict[str, str], json.loads(pending.read_text(encoding="utf-8")))
    at = datetime.fromisoformat(fields["launched_at"])
    prompt = f"/showrunner:produce {promotion.child.doc} resume"
    transcript = herdr.SessionTranscript(target, promotion.native.session_id)
    outcome = herdr.submitted_prompt(transcript, prompt, at)
    if outcome.state != "confirmed":
        outcome = herdr.Herdr(place.session).submit_opening_prompt(
            place.pane, herdr.OpeningPrompt(prompt, transcript, may_type=False), at, 90_000)
    if outcome.state != "confirmed":
        print(f"{prefix}: {outcome.reason}", file=sys.stderr)
        return add_showrunner.SESSION_NOT_READY
    if not add_showrunner.showrunner_appeared(promotion.child.name):
        return 1
    return showrunners.main(["attach", promotion.child.name, promotion.parent.name])


def stop(promotion: Promotion) -> bool:
    """Stop the director and retain its workers for the promoted holder."""
    return stop_director(promotion.unit, promotion.marked, promotion.native)


def stop_director(name: str, marked: unit_lookup.LabeledSession, native: Director) -> bool:
    """Stop the director and retain its workers for the next role."""
    record = staff.snapshot()
    row = record.by_member_reference(native.session_id)
    unresolved = stop_resume.stop_unit_workers(row.id, record) if row is not None else []
    deadline = worker_lifecycle.effective_deadline()
    result = (stop_resume.stop(native.session_id, "codex", deadline=deadline)
              if isinstance(native, BoundCodexDirector) else stop_resume.stop(native.session_id, deadline=deadline))
    stopped = isinstance(result, (stop_resume.Stopped, stop_resume.NotRunning))
    if stopped and not unresolved:
        place = marked.place
        client = herdr.Herdr(place.session)
        try:
            panes = client.panes()
            tabs = {pane.get("tab_id", "") for pane in panes if pane["pane_id"] == place.pane}
            workers = record.children(row.id, "worker") if row is not None else []
            entries = pane_launch.read(pane_launch.record_directory() / f"{client.session}.json")
            evidence = pane_launch.NativePaneEvidence(panes, client.scan_row_panes(record, [dict(pane) for pane in panes]))
            shells: list[tuple[str, dict[str, object]]] = []
            for worker in workers:
                try:
                    matches = pane_launch.reference_panes(pane_launch.StaffLaunchReference(worker.id), record, client,
                                                         entries, evidence=evidence)
                except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                    print(f"anomaly: {worker.name}: {' '.join(str(error).splitlines())}", file=sys.stderr)
                    continue
                shells.extend((worker.name, pane) for pane in matches if pane.get("tab_id", "") in tabs)
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            print(f"anomaly: {name}: {' '.join(str(error).splitlines())}", file=sys.stderr)
            shells = []
        for worker_name, pane in shells:
            try:
                if isinstance(client.pane_activity(str(pane["pane_id"])), herdr.PaneAtShell) and not client.close_tab_confirmed(
                        str(pane["pane_id"]), terminal=str(pane.get("terminal_id", ""))):
                    print(f"anomaly: {worker_name}: old worker shell close failed", file=sys.stderr)
            except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                print(f"anomaly: {worker_name}: {' '.join(str(error).splitlines())}", file=sys.stderr)
        try:
            client.wait_for_shell_after_stop(place.pane)
            if not client.close_tab_confirmed(place.pane, target=native.session_id):
                print(f"anomaly: {name}: old director tab close failed", file=sys.stderr)
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            print(f"anomaly: {name}: {' '.join(str(error).splitlines())}", file=sys.stderr)
    return stopped


def showrunner_account_directory(*, test_role: bool = False, preview: bool = False) -> Path:
    from scripts.accounts import accounts
    try:
        selected = accounts.account_for_group_launch("showrunner", resume=True, test_role=test_role, prepare=not preview)
        if preview:
            prepared = accounts.prepared_account_preview(selected.label, resume=True)
            if isinstance(prepared, accounts.AccountRefused):
                raise Refusal(prepared.reason)
    except accounts.AccountsError as error:
        raise Refusal(str(error)) from error
    return selected.dir


def account_line() -> str:
    return "showrunners account"


def restore_line(promotion: Promotion) -> str:
    """Resume the stopped unit with its type. add_unit reads the saved plan from the unit record."""
    config = unit_config.read(promotion.worktree, cleanup=False)
    if isinstance(config, unit_config.ConfigMissing):
        return f"add_unit.py with --unit-type {promotion.unit_type} --resume {promotion.native.session_id}; {config.reason}"
    return "~/.claude/scripts/lib/py ~/.claude/scripts/production/add_unit.py " + shlex.join([
        "--production", promotion.parent.name, promotion.unit,
        "--unit-type", promotion.unit_type,
        "--resume", promotion.native.session_id, "--cwd", str(promotion.worktree)])


def default_document(parent: Production, name: str, record: staff.StaffSnapshot) -> Path:
    """Find the unit's recorded production document before any role change."""
    pending = promotion_record(parent, name)
    if pending.is_file():
        fields = cast(dict[str, str], json.loads(pending.read_text()))
        return Path(fields["child_doc"])
    selected = staff_sources.member(staff_sources.UnitMember(parent.name, name), record)
    if isinstance(selected, staff_sources.MemberFound) and isinstance(selected.row.worktree, staff.PresentWorktree):
        worktree = selected.row.worktree.path
        saved = unit_config.read(worktree, cleanup=False)
        if isinstance(saved, unit_config.UnitConfig) and isinstance(saved.plan, unit_config.PlanFile):
            try:
                return production_candidate(worktree / saved.plan.path, name)
            except Refusal:
                pass
        found: list[Path] = []
        for folder, directories, files in worktree.walk():
            directories[:] = [directory for directory in directories if directory not in (".git", "target")]
            for filename in sorted(files):
                if Path(filename).suffix.casefold() != ".md":
                    continue
                try:
                    found.append(production_candidate(folder / filename, name))
                except Refusal:
                    continue
        if len(found) == 1:
            return found[0]
        candidates = "; candidates: " + ", ".join(str(path) for path in sorted(found)) if found else ""
        raise Refusal(f"doc default is missing or ambiguous; looked in {worktree / '.unit.toml'} and {worktree}{candidates}")
    raise Refusal(f"doc default is missing; looked in staff row {name} under {parent.name}")


def production_candidate(path: Path, name: str) -> Path:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise Refusal(f"{path}: cannot read the production document: {error}") from error
    if not staff.declares_merge_checkout(lines) and not any(
        line == "# Production" or line.startswith(("# Production — ", "> **Status: PRODUCTION")) for line in lines
    ):
        raise Refusal(f"{path}: no production heading")
    return read_new_production(path, name).doc


def _staff_parent(selector: str, child: str, record: staff.StaffSnapshot) -> str:
    qualifier, _, name = selector.rpartition("/")
    completed: list[str] = []
    # A converted unit has its new name. Its parent still holds the journal under the old name.
    for row in record.find():
        if base_kind(row.kind) != "showrunner" or row.name != child:
            continue
        parent = record.parent_of(row)
        if parent is None or (qualifier and parent.name != qualifier) or base_kind(parent.kind) != "showrunner":
            continue
        pending = promotion_record(read_production(parent, record), name)
        if pending.is_file():
            fields = cast(dict[str, object], json.loads(pending.read_text()))
            if fields.get("session_id") == row.current_session and fields.get("unit") == name:
                return parent.name
        else:
            receipt = completion_receipt.read_receipt(pending.with_suffix(".done.json"), record)
            if isinstance(receipt, completion_receipt.OwnedReceipt) and receipt.owner.id == row.id:
                completed.append(parent.name)
    if qualifier:
        row = record.by_path(selector)
        units = [row] if row is not None and base_kind(row.kind) == "unit" else []
    else:
        units = [row for row in record.find() if base_kind(row.kind) == "unit" and row.name == name]
    parents = sorted(parent.name for row in units if (parent := record.parent_of(row)) is not None
                     and base_kind(parent.kind) == "showrunner")
    if len(parents) > 1:
        choices = ", ".join(f"{parent}/{name}" for parent in parents)
        raise Refusal(f"Several units have the name {name}. Choose one of {choices}.")
    if parents:
        return parents[0]
    if completed:
        return completed[0]
    raise Refusal(f"No unit named {selector} exists in staff. Run agents status.")


def _promotion_profile(promotion: Promotion, record: staff.StaffSnapshot) -> models_registry.ResolvedProfile:
    configuration = models_registry.LaunchModelConfiguration(*models_registry.preview_snapshot())
    name = promotion.child.name
    row = record.by_current_session(promotion.native.session_id)
    test = row is not None and is_test_kind(row.kind)
    if (row is None or base_kind(row.kind) != "unit" or test != is_test_kind(promotion.parent.owner.kind)
            or not test and not staff.has_director_profile(record, (row,))):
        return add_showrunner.showrunner_profile(name, None, record, configuration)

    child = replace(row, kind="test_showrunner" if test else "showrunner", name=name, unit_type=staff.NotUnit(),
                    worktree=staff.WORKTREE_UNFILLED, doc=staff.LiveDoc(remote.local_machine(), promotion.child.doc.resolve()),
                    showrunner_log=promotion.child.log_binding)
    desired = replace(record, rows=tuple(child if item.id == row.id else item for item in record.rows))
    try:
        transitions, operation = staff.promotion_profiles(record, desired, child, configuration.text)
    except staff.StaffRefused as error:
        raise Refusal(str(error)) from error
    changes = [registry_rows.RowChange(item.section, item.key,
               f"{item.key}={item.after.value}" if isinstance(item.after, staff.ProfileRowPresent) else "")
               for item in transitions if item.before != item.after]
    text = registry_rows.replay(configuration.text, changes, False)
    projected = configuration._replace(text=text, rows=registry_rows.configuration_rows(text))
    if operation:
        return models_registry.resolve_profile("showrunner", name, "", child.id, "", projected,
                                               kind=child.kind, profile_operation=operation)
    return add_showrunner.showrunner_profile(name, child, desired, projected)


def _main(args: argparse.Namespace, parent_source: add_showrunner.Parent, record: staff.StaffSnapshot) -> int:
    agents = isinstance(parent_source, add_showrunner.StaffParent)
    prefix = "agents promote" if agents else "promote_showrunner"
    preview = cast(bool, args.check)
    unit_name = cast(str, args.unit)
    if agents:
        unit_name = unit_name.rpartition("/")[2]
    child_name = cast(str, args.production) or unit_name
    staff.validate_unit_name_for_write(child_name)
    document = cast(Path | ProductionDocumentDefault, args.doc)
    model = cast(str, args.model) if not agents else ""
    effort = cast(str, args.effort) if not agents else ""
    try:
        parent_name = parent_source.name if isinstance(parent_source, add_showrunner.StaffParent) else showrunners.own_name()
        if parent_name:
            parent = read_production(parent_name, record=record)
            journal = promotion_record(parent, unit_name)
            receipt = (completion_receipt.NoReceipt() if journal.exists() else
                       completion_receipt.read_receipt(journal.with_suffix(".done.json"), record))
            if isinstance(receipt, completion_receipt.OwnedReceipt):
                if isinstance(receipt.owner.doc, staff.WrappedDoc):
                    raise Refusal(f"{receipt.owner.name}: showrunner is wrapped; cannot complete this promotion")
                old = staff_sources.member(staff_sources.UnitMember(parent.name, unit_name), record)
                child_doc = receipt.fields.get("child_doc")
                if (base_kind(receipt.owner.kind) == "showrunner" and isinstance(child_doc, str)
                        and receipt.owner.name == child_name
                        and (isinstance(old, staff_sources.NoSuchMember)
                             or isinstance(old.row.worktree, staff.RemovedWorktree))):
                    print(f"{unit_name} already promoted")
                    return 0
        if isinstance(document, ProductionDocumentDefault):
            document = default_document(read_production(parent_name, record=record), unit_name, record)
        path = cast(Path | None, args.log)
        binding = staff.ShowrunnerLog(path) if path is not None else production_doc.DefaultShowrunnerLog.NEW_PRODUCTION
        promotion = checked(unit_name, child_name, document, record=record, log=binding,
                            parent_source=parent_source, preview=preview)
        if agents:
            profile = _promotion_profile(promotion, record)
            model, effort = profile.settings.model, profile.settings.effort
            family = "Codex" if isinstance(promotion.native, BoundCodexDirector) else "Claude"
            if profile.settings.kind != family.lower():
                other = "Claude" if family == "Codex" else "Codex"
                refusal = f"A {family} unit cannot resume with a {other} showrunner profile."
                if profile.key != "showrunner.model":
                    raise Refusal(f"{refusal} Run agents promote {unit_name} NEW_NAME.")
                member = f"{promotion.parent.name}/{promotion.unit}"
                current = models_registry.resolve_owned_profile(
                    models_registry.resolve_profile_owner("unit", member, record),
                    models_registry.LaunchModelConfiguration(*models_registry.preview_snapshot()),
                    requested_family="codex" if family == "Codex" else "claude").settings
                raise Refusal(f"{refusal} Run agents set-model units {current.model} {current.effort} --member {member}. "
                              + "Then repeat the promotion.")
        pending = promotion_record(promotion.parent, promotion.unit)
        if promotion.test_config_dir is not None:
            target_directory = promotion.test_config_dir
        elif pending.exists():
            target_directory = Path(cast(dict[str, str], json.loads(pending.read_text(encoding="utf-8")))["target"])
        elif isinstance(promotion.native, BoundCodexDirector):
            target_directory = promotion.native.home
        else:
            target_directory = showrunner_account_directory(preview=preview)
        moved = account_line()
    except (Refusal, ValueError, OSError) as refusal:
        print(f"{prefix}: {refusal}", file=sys.stderr)
        return 2
    unit = promotion.unit
    if preview:
        directory = session_staff.production_session_directory(promotion.child.doc)
        if agents:
            from scripts.accounts import accounts

            account = (accounts.codex_home_label(target_directory) if isinstance(promotion.native, BoundCodexDirector)
                       else accounts.claude_config_label(target_directory))
            print(f"Unit {unit}, showrunner {child_name}, parent {promotion.parent.name}")
            print(f"Document {promotion.child.doc}, folder {directory}")
            print(f"Account {account}, model {model}, effort {effort}")
            return 0
        print(f"check: ok — would stop {unit} (herdr {promotion.marked.place.session}), resume it as the showrunner of "
              + f"{promotion.child.name} in {directory} under {promotion.parent.name}, and preserve its native row; {moved}")
        return 0
    parent_member = staff_sources.member(staff_sources.ShowrunnerMember(promotion.parent.name), record)
    parent_row = parent_member.row if isinstance(parent_member, staff_sources.MemberFound) else None
    if parent_row is None:
        print(f"{prefix}: {promotion.parent.name}: native showrunner identity is missing", file=sys.stderr)
        return 2
    retained = record.by_current_session(promotion.native.session_id)
    if retained is not None and not is_test_kind(retained.kind):
        retained = None
    with (build_folders.hold_checkout_publication(promotion.worktree),
          retained_director_operation(retained, parent_row, promotion.native.session_id)):
        _ = staff_sources.ensure_staff_showrunner(promotion.parent, runtime_id=parent_row.current_session)
        was_pending = pending.exists()
        if not was_pending:
            save_promotion(promotion, target_directory)
        codex = isinstance(promotion.native, BoundCodexDirector)
        try:
            converted = record.by_current_session(promotion.native.session_id)
            if was_pending and (agents or codex) and converted is not None and base_kind(converted.kind) == "showrunner":
                # The launch receipt recovers the converted director.
                stopped = True
            else:
                current = unit_lookup.labeled_session(promotion.parent.name, unit) if was_pending else promotion.marked
                if current is not None and isinstance(current.claude, unit_lookup.LiveClaude):
                    if current.claude.session_id != promotion.native.session_id or codex:
                        raise Refusal(f"{unit} now runs a different conversation; kept its promotion record")
                    promotion = promotion._replace(marked=current, native=current.claude)
                elif codex and current is not None and isinstance(current.identity, unit_lookup.LiveSession):
                    if current.identity.id != promotion.native.session_id:
                        raise Refusal(f"{unit} now runs a different conversation; kept its promotion record")
                    promotion = promotion._replace(marked=current)
                stopped = stop(promotion)
        except (OSError, Refusal) as refusal:
            print(f"{prefix}: {refusal}", file=sys.stderr)
            return 2
        if not stopped:
            print(f"{unit}: stop is not proved; promotion remains pending")
            return 1
        native = staff.native_id(promotion.native.session_id)
        document = staff.LiveDoc(remote.local_machine(), promotion.child.doc.resolve())
        retained = record.by_current_session(native)
        previous = (retained.worktree if retained is not None and isinstance(retained.worktree, staff.PresentWorktree)
                    else staff.PresentWorktree(remote.local_machine(), promotion.worktree))
        new_member = staff_sources.MemberFound(staff.promote_unit(
            retained.id if retained is not None else native, name=promotion.child.name, parent=parent_row.id,
            doc=document, showrunner_log=promotion.child.log_binding, previous=previous))
        if retained is not None and base_kind(retained.kind) == "showrunner":
            new_member = staff_sources.MemberFound(staff_sources.ensure_staff_showrunner(promotion.child))
        try:
            from scripts.production import showrunner_parent
            showrunner_parent.save_notice(promotion.child.name, showrunner_parent.PendingParentNotice("attach", promotion.parent.name))
            def start(account: list[str]) -> int:
                arguments = ["--production", promotion.child.name, "--model", model, "--effort", effort,
                             "--resume", promotion.native.session_id, "--cwd", str(promotion.worktree), *account]
                if agents:
                    return add_showrunner.main(arguments, parent=parent_source)
                return add_showrunner.main(arguments)

            if isinstance(promotion.native, BoundCodexDirector):
                started = start(promotion.native.account_arguments())
            elif was_pending and showrunners.current_name(promotion.child.name):
                started = showrunners.main(["attach", promotion.child.name, promotion.parent.name])
            else:
                observed = sessions.session_liveness(promotion.native.session_id) if was_pending else sessions.SessionNotLive()
                if isinstance(observed, sessions.SessionLivenessUnknown):
                    raise Refusal(f"cannot tell whether session {promotion.native.session_id} runs: {observed.reason}")
                if isinstance(observed, sessions.LiveSessionProcess):
                    started = finish_child(promotion, target_directory, pending, observed.pid, prefix=prefix)
                else:
                    started = start(["--config-dir", str(target_directory)])
        except (staff.StaffRefused, staff.StaffUnreadable):
            raise
        except (Refusal, OSError, herdr_types.HerdrFailure) as error:
            print(f"{prefix}: {error}", file=sys.stderr)
            return 1
        if started == 2:
            print(f"{unit} is stopped and did not start as a showrunner. "
                  + f"Bring it back as the unit it was with: {restore_line(promotion)}")
            return 1
        code = finish(promotion, started, moved)
        if code == 0:
            code = int(worker.restore(new_member.row.id))
        if code == 0:
            fields = cast(dict[str, object], json.loads(pending.read_text(encoding="utf-8")))
            _ = fields.pop("showrunner_log", None)
            completion_receipt.write_receipt(pending.with_suffix(".done.json"), new_member.row.id, fields)
            pending.unlink(missing_ok=True)
        return code


def finish(promotion: Promotion, started: int, moved: str) -> int:
    """Say what is still owed by a unit that now runs as the child's session."""
    unit = promotion.unit
    if started == add_showrunner.SESSION_NOT_READY:
        print(f"{unit} is open as the session {promotion.child.name}, but its showrunner prompt is not proven to have run. "
              + f"Look at it with `{herdr.attach_hint(promotion.child.name, promotion.child.name)}`; unless it runs the production, type: "
              + f"/showrunner:produce {promotion.child.doc} resume")
        return 1
    print(f"{unit} is now the showrunner of {promotion.child.name}; {moved}")
    return started


def main(argv: list[str], *, agents: bool = False) -> int:
    parser = argparse.ArgumentParser(prog="agents promote" if agents else None,
                                     description="Promote a unit to child showrunner.")
    _ = parser.add_argument("unit", metavar="UNIT")
    if agents:
        _ = parser.add_argument("production", metavar="NEW_NAME", nargs="?", default="")
    else:
        _ = parser.add_argument("--production", default="", help="the child's staff name")
        _ = parser.add_argument("--model", required=True, help="pass your own model id")
        _ = parser.add_argument("--effort", required=True, help="pass your own effort level")
    _ = parser.add_argument("--doc", type=Path, default=ProductionDocumentDefault(), metavar="PATH")
    _ = parser.add_argument("--log", type=Path, metavar="PATH", help="log path relative to the showrunner checkout")
    _ = parser.add_argument("--dry-run" if agents else "--check", dest="check", action="store_true")
    args = parser.parse_args(argv)
    preview = cast(bool, args.check)

    def run() -> int:
        with (herdr.reboot_lock() if agents and not preview else nullcontext(),
              nullcontext() if preview else staff.operation()):
            record = staff.snapshot()
            parent: add_showrunner.Parent = add_showrunner.CALLER
            if agents:
                selector = cast(str, args.unit)
                try:
                    name = _staff_parent(selector, cast(str, args.production) or selector.rpartition("/")[2], record)
                    parent = add_showrunner.StaffParent(name, shlex.join(["agents", "promote", *argv]))
                except (Refusal, OSError, ValueError) as error:
                    print(f"agents promote: {error}", file=sys.stderr)
                    return 2
            return _main(args, parent, record)
    return staff.cli_result(run)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
