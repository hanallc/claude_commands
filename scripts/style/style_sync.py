#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Notify standing style productions and record workspace lint coverage."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path

from scripts.lib import build_folders, conf, copy_record, process_group
from types import MappingProxyType
from typing import Literal, cast

SCRIPTS = Path(__file__).resolve().parents[1]

from scripts.style.add_style import NoStyleProduction, standing_style_production
from scripts.production.production_doc import Refusal
from scripts.production import session_staff, staff
from scripts.copies import copies
from scripts.message import send_result, send_budget, session_send
from scripts.production import showrunners
from scripts.style import style_ledger
from scripts.style import rules as rule_catalog
from scripts.style import _rule_request, lint_dir, style_config, style_reader
from scripts.style import style_plan
from scripts.style.lint_dir import VERIFIER_FILE, LintCompleted, LintPreparationFailed, OwnerRecord, git, lint_prefix
from scripts.style.unit_files import changed_files
from scripts.lib.process_failure import failure_detail
from scripts.lib import scratch

PYTHON = SCRIPTS / "lib/py"
SEND_SECONDS = 10
ROSTER = SCRIPTS / "message/roster.py"
SHOWRUNNERS = SCRIPTS / "production/showrunners.py"
VERIFY = SCRIPTS / "direct/verify.sh"
TOOLS: tuple[style_ledger.LintTool, ...] = ("clippy", "mend", "rustfmt")
# Each lint run owns one `style-sync-lint-*` dir here; a later run removes the dir of a run that was killed.
LINT_TEMP_PARENT: Path | build_folders.InheritedTemporaryParent = build_folders.InheritedTemporaryParent()
CHILD_STOP_SECONDS = 5.0
# send.py's QUEUED (exit 1) keeps the notice for the parent's session, so it arrives later.
HandoffDelivery = Literal["sent", "queued"]


@dataclass(frozen=True)
class ToolLintRecord:
    tool: style_ledger.LintTool
    passed: bool
    diagnostics: Mapping[str, int]


@dataclass(frozen=True)
class ConfiguredStyleProduction:
    name: str
    config: style_config.StyleRepositoryConfig


@dataclass(frozen=True)
class DirectUnitSync:
    """A direct sync uses the parent route and the unit's current branch."""
    route: style_config.ParentUnitRoute
    branch: session_staff.Branch
    unit: staff.StaffId
    worktree: Path


@dataclass(frozen=True)
class NoDirectRoute:
    """The repository has no configured direct style unit."""


def sync_productions(repo: Path) -> tuple[ConfiguredStyleProduction, ...]:
    """Find style configurations in this repository's worktrees."""
    trees = tuple(Path(line.removeprefix("worktree ")).resolve() for line in
                  git(repo, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree "))
    productions: list[ConfiguredStyleProduction] = []
    for row in staff.snapshot().find(kind="showrunner"):
        if not isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) or not row.doc.path.is_file():
            continue
        document = row.doc.path.resolve()
        if not any(document.is_relative_to(tree) for tree in trees):
            continue
        lines = row.doc.path.read_text().splitlines()
        if not style_config.has_style_units(lines):
            continue
        config = style_config.read_config(row.doc.path)
        if isinstance(config.route, style_config.ParentUnitRoute) and not config.assignments:
            continue
        productions.append(ConfiguredStyleProduction(row.name, config))
    return tuple(productions)


def direct_route(repo: Path, unit: str = "") -> DirectUnitSync | NoDirectRoute:
    """Resolve the parent route and the unit branch for a direct sync."""
    productions = tuple(production for production in sync_productions(repo)
                        if isinstance(production.config.route, style_config.ParentUnitRoute))
    if not productions:
        return NoDirectRoute()
    assignments = tuple(assignment for production in productions for assignment in production.config.assignments)
    if not unit:
        if len(assignments) != 1:
            raise Refusal("specify --unit for a repository with multiple direct style units")
        unit = assignments[0].unit
    if unit not in {assignment.unit for assignment in assignments}:
        raise Refusal(f"{unit}: no direct style assignment in this repository")
    record = staff.snapshot()
    route = style_config.config_for_unit(unit, record).route
    assert isinstance(route, style_config.ParentUnitRoute)
    row = next(row for row in record.find(kind="unit") if row.name == unit)
    branch = session_staff.RowResolver(record, rows=(row,)).unit_branch(row)
    if not isinstance(branch, session_staff.Branch):
        raise style_config.StyleConfigError(f"{row.name}: {branch.reason}")
    if not isinstance(row.worktree, staff.PresentWorktree):
        raise style_config.StyleConfigError(f"{row.name}: no unit worktree")
    return DirectUnitSync(route, branch, row.id, row.worktree.path)


def sync_notice(address: str, target: str, branch: str, tip: str) -> None:
    caller = showrunners.own_name() or "style_sync"
    sent = subprocess.run(session_send.send_argv("--to", address, "--from", caller,
        "--text", f"branch point {branch} moved to {tip[:7]}; sync.",
        "--key", f"style-sync:{target}",
        "--timeout", str(SEND_SECONDS), python_interpreter=PYTHON,
        urgent=False,
    ), capture_output=True, text=True, check=False, timeout=send_budget.seconds(SEND_SECONDS))
    outcome = send_result.send_outcome(sent.returncode, sent.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        if outcome.header.outcome in {"sent", "skipped", "kept", "replaced"}:
            return
        if outcome.header.outcome == "retry":
            raise Refusal(f"send.py: needs a retry: {outcome.header.detail}")
    raise Refusal(f"send.py: {failure_detail(sent)}")


def notify(repo_dir: Path, branch: str, tip: str) -> None:
    """A failed notification must never turn a completed merge into a failure."""
    try:
        branch = branch.removeprefix("refs/heads/")
        for production in sync_productions(repo_dir):
            if production.config.route.branch_point.removeprefix("refs/heads/") != branch:
                continue
            if isinstance(production.config.route, style_config.ParentUnitRoute):
                directors = _waiting_directors(production.name)
                targets = tuple(assignment.unit for assignment in production.config.assignments)
            else:
                directors = (WaitingUnitDirector(production.name, runner_value("address", production.name)),)
                targets = (production.name,)
            for target in targets:
                try:
                    sync_notice(director_address(directors, target), target, branch, tip)
                except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
                    if isinstance(production.config.route, style_config.StyleShowrunnerRoute):
                        raise
                    print(f"style_sync: notify {target}: " + " ".join(str(error).splitlines()))
    except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
        detail = " ".join(str(error).splitlines()).removeprefix("style_sync: ")
        print("style_sync: notify: " + detail)


def lint_temp_parent() -> Path:
    """Read the current temporary parent unless a test supplies its own parent."""
    if isinstance(LINT_TEMP_PARENT, Path):
        return LINT_TEMP_PARENT
    return build_folders.inherited_temporary_parent()


def _tool_records(reply: dict[str, object]) -> tuple[ToolLintRecord, ...]:
    records: list[ToolLintRecord] = []
    for item in style_reader.json_list(reply["records"]):
        row = style_reader.json_object(item)
        counts = {path: style_reader.json_integer(count)
                  for path, count in style_reader.json_object(row["diagnostics"]).items()}
        records.append(ToolLintRecord(cast(style_ledger.LintTool, row["tool"]), row["passed"] is True,
                                      MappingProxyType(counts)))
    if tuple(record.tool for record in records) != TOOLS:
        raise Refusal("incomplete workspace lint records")
    return tuple(records)


def lint_records(output: str, checkout: Path) -> tuple[ToolLintRecord, ...]:
    """Read verify's workspace tool boundaries, retaining diagnostic file counts."""
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        with _rule_request.session():
            return _tool_records(_rule_request.read("lint_records", scope="output", output=output, checkout=str(checkout)))
    passed = dict.fromkeys(TOOLS, False)
    diagnostics: dict[style_ledger.LintTool, dict[str, int]] = {tool: {} for tool in TOOLS}
    active: style_ledger.LintTool | None = None
    for line in re.sub(r"\x1b\[[0-9;]*m", "", output).splitlines():
        marker = re.fullmatch(r"style-lint: (clippy|mend|rustfmt) (start|passed)", line)
        if marker:
            tool = cast(style_ledger.LintTool, marker[1])
            active = tool if marker[2] == "start" else None
            if marker[2] == "passed":
                passed[tool] = True
            continue
        if active is None:
            continue
        location = re.search(r"(?:-->|:::|Diff in)\s+(.+?):\d+(?::\d+)?", line)
        if location:
            path = Path(location[1])
            if path.is_absolute():
                try:
                    path = path.relative_to(checkout)
                except ValueError:
                    continue
            name = path.as_posix().removeprefix("./")
            diagnostics[active][name] = diagnostics[active].get(name, 0) + 1
    return tuple(ToolLintRecord(tool, passed[tool], MappingProxyType(diagnostics[tool])) for tool in TOOLS)


def _sync_plan(ledger: style_ledger.Ledger, **request: object) -> object:
    plan = cast(Callable[[object], object], getattr(ledger, "_handoff_plan"))
    return plan(request)


def own_handoff(repo: Path, tip: str, style_branch: str, unit: str = "") -> int:
    """Compare the tip with the unit branch or the style branch."""
    tip = git(repo, "rev-parse", "--verify", f"{tip}^{{commit}}")
    sync = direct_route(repo, unit)
    rust = style_config.ticket_source() is style_config.ReaderSource.RUST
    comparison_branch = sync.branch.name if isinstance(sync, DirectUnitSync) else style_branch
    if isinstance(sync, DirectUnitSync):
        style_branch = sync.route.receiving_branch
        worktree = sync.worktree.resolve()
        with style_ledger.publication_lock(worktree), style_ledger.open_ledger(repo) as ledger:
            _ = style_plan.recover_publication(worktree, ledger)
            opened = ledger.ticket_open(str(sync.unit))
            if rust:
                action = _sync_plan(ledger, own=[ticket["state"] for ticket in opened])
                if action == "inspect":
                    action = _sync_plan(ledger, changed=bool(changed_files(worktree)))
                wait = action == "wait"
            else:
                wait = any(ticket["state"] == "assigned" for ticket in opened) or bool(changed_files(worktree))
            if wait:
                ledger.wait_for_sync(str(sync.unit))
                return 4
            _ = git(worktree, "merge", "--ff", "--no-edit", tip)
            for ticket in opened:
                ledger.check_ticket_pipeline(ticket["id"])
            pending = style_ledger.publication_path(worktree, "pending-sync")
            if pending.exists():
                target = pending.read_text().strip()
                status = subprocess.run(["git", "-C", str(worktree), "merge-base", "--is-ancestor", target, "HEAD"],
                                        capture_output=True, check=False).returncode
                clear = _sync_plan(ledger, clear_pending=status) if rust else status == 0
                if clear:
                    pending.unlink()
            ledger.clear_sync_wait(str(sync.unit))
    style_branch = "refs/heads/" + style_branch.removeprefix("refs/heads/")
    comparison_branch = "refs/heads/" + comparison_branch.removeprefix("refs/heads/")
    tree = git(repo, "rev-parse", "--verify", f"{tip}^{{tree}}")
    other = git(repo, "rev-parse", "--verify", f"{comparison_branch}^{{tree}}")
    if not rust and tree != other:
        return 1
    with style_ledger.open_ledger(repo) as ledger:
        if rust and not _sync_plan(ledger, same_tree=(tree, other)):
            return 1
        ledger.set_tip(tip, style_branch)
        ledger.tip_done(tip, "own hand-off")
    print("seen (own hand-off: synced with no lint run)")
    return 0


def probe(send: Callable[[int, int], None], target: int) -> bool:
    """Signal 0 only checks; another user's process or an out-of-range id counts as running."""
    try:
        send(target, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError):
        pass
    return True


def lint_run_running(directory: Path, owner_record: OwnerRecord) -> bool:
    """The sweep only probes the verifier group: a reused group id must never get a signal."""
    # Order: owner dead first, then read verifier.pgid, then the caller deletes (see VERIFIER_WRAPPER).
    if probe(os.kill, owner_record.owner):
        return True
    if lint_dir.use_supervisor():
        try:
            group = lint_dir.verifier_group(directory)
        except FileNotFoundError:
            return False
        return probe(process_group.send_process_group, group)
    verifier_file = directory / VERIFIER_FILE
    if not verifier_file.exists():
        return False
    group = int(verifier_file.read_text())
    if group <= 0:
        raise ValueError(f"{VERIFIER_FILE} names no process group")
    return probe(process_group.send_process_group, group)


@dataclass(frozen=True)
class LintSession:
    start: Callable[[], None]
    read: Callable[[], str]


@contextmanager
def lint_session(common_dir: Path, checkout: Path, tip: str, owner: str) -> Generator[LintSession]:
    locks = copies.COMMAND_LOCKS.get()
    command = [sys.executable, "-m", "scripts.style.lint_keeper", str(os.getpid()), str(common_dir),
               str(lint_temp_parent()), str(checkout), tip, owner, str(VERIFY), str(CHILD_STOP_SECONDS),
               *map(str, locks)]
    with subprocess.Popen(command, cwd=SCRIPTS.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, start_new_session=True, pass_fds=locks) as keeper:
        writer, reader = keeper.stdin, keeper.stdout
        assert writer is not None and reader is not None

        def start() -> None:
            _ = writer.write("\n")
            writer.flush()

        try:
            yield LintSession(start, reader.readline)
        finally:
            with suppress(BrokenPipeError):
                writer.close()


def verify_lint(session: LintSession) -> LintCompleted:
    reply = session.read()
    if lint_dir.use_supervisor():
        with _rule_request.session():
            answer = lint_dir.supervise("reply", line=reply, started=False)
            if answer.get("start"):
                session.start()
                reply = session.read()
                answer = lint_dir.supervise("reply", line=reply, started=True)
            if answer.get("malformed"):
                return cast(LintCompleted, json.loads(reply))
            return cast(LintCompleted, answer["result"])
    if reply == "ready\n":
        session.start()
        reply = session.read()
    if not reply:
        raise Refusal("lint keeper exited before it returned a result")
    result = cast(LintCompleted | LintPreparationFailed, json.loads(reply))
    if "error" in result:
        raise Refusal(result["error"])
    return result


def _cleanup(path: Path, review: str, **facts: object) -> bool:
    try:
        reply = _rule_request.read("lint_cleanup", review=review, **facts)
        if "refusal" in reply:
            raise Refusal(f"{path}: {style_reader.json_text(reply['refusal'])}")
        if type(reply.get("allowed")) is not bool or (not reply["allowed"] and review not in (
                "folder", "candidate", "complete", "stable", "recovery", "unlink")):
            raise Refusal(f"{path}: missing cleanup decision")
        return reply["allowed"] is True
    except (OSError, ValueError) as error:
        raise style_reader.ReaderError(f"{path}: {error}") from error


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _checkout_fact(info: os.stat_result | None) -> object:
    if info is None:
        return "missing"
    kind = "link" if stat.S_ISLNK(info.st_mode) else "directory" if stat.S_ISDIR(info.st_mode) else "other"
    return {kind: _identity(info)}


def _review_entries(entries: dict[str, tuple[int, ...]]) -> dict[str, tuple[int, ...]]:
    return {name: identity[:3] if stat.S_ISDIR(identity[2]) else identity for name, identity in entries.items()}


@contextmanager
def _hold_lint_busy_mark(parent: build_folders.AuthorizedRemovalParent) -> Generator[None]:
    with ExitStack() as opened:
        try:
            descriptor = opened.enter_context(parent.open_file(scratch.BUSY))
        except FileNotFoundError:
            pass
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.path.samestat(os.fstat(descriptor), parent.check_entry(scratch.BUSY)):
                raise Refusal(f"{parent.path}: the busy mark changed")
        yield


@dataclass(frozen=True)
class LintRegistration:
    name: str
    identity: os.stat_result
    entry: build_folders.AuthorizedRemovalParent
    common: build_folders.AuthorizedRemovalParent

    def review(self, tree: build_folders.AuthorizedRemovalParent) -> scratch.CheckedCheckoutReview:
        marker = tree.read_file(".git").strip()
        location = marker.removeprefix("gitdir:").strip()
        if lint_dir.use_supervisor():
            _ = _cleanup(tree.path, "registration", marker=marker, destination=os.path.normpath(tree.path / location),
                         entry=str(self.entry.path), common=os.path.normpath(self.entry.path / self.entry.read_file("commondir").strip()),
                         expected_common=str(self.common.path))
        elif (not marker.startswith("gitdir:") or not location
                or Path(os.path.normpath(tree.path / location)) != self.entry.path
                or Path(os.path.normpath(self.entry.path / self.entry.read_file("commondir").strip())) != self.common.path):
            raise Refusal(f"{tree.path}: the checkout does not name the selected Git registration")
        return scratch.CheckedCheckoutReview(tree, self.entry, self.common)

    def complete(self, files: tuple[str, ...]) -> bool:
        try:
            entries = _lint_checkout_entries(self.entry)
            if lint_dir.use_supervisor():
                return _cleanup(self.entry.path, "complete", files=files, entries=list(entries),
                                regular=[name for name, info in entries.items() if stat.S_ISREG(info[2])])
            return all(name in entries for name in files) and all(
                name in entries and stat.S_ISREG(entries[name][2]) for name in ("HEAD", "gitdir", "commondir"))
        except OSError:
            return False


@dataclass(frozen=True)
class LintCheckoutReview:
    entries: dict[str, tuple[int, ...]]
    head: str
    registration_files: tuple[str, ...] = ()


def _lint_checkout_entries(tree: build_folders.AuthorizedRemovalParent) -> dict[str, tuple[int, ...]]:
    """Record the checkout entries through the held directory."""
    entries: dict[str, tuple[int, ...]] = {}

    def inspect(folder: build_folders.AuthorizedRemovalParent, relative: Path) -> None:
        for name in os.listdir(folder.directory):
            path = relative / name
            info = folder.check_entry(name)
            entries[str(path)] = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                  info.st_mtime_ns, info.st_ctime_ns)
            if stat.S_ISDIR(info.st_mode):
                with folder.open_child(name, info) as child:
                    inspect(child, path)

    inspect(tree, Path("."))
    return entries


def _review_lint_checkout(tree: build_folders.AuthorizedRemovalParent) -> LintCheckoutReview:
    """Check saved work from the checkout descriptor."""
    entries = _lint_checkout_entries(tree)
    if ".git" not in entries:
        return LintCheckoutReview(entries, "")
    if not (stat.S_ISREG(entries[".git"][2]) or stat.S_ISDIR(entries[".git"][2])):
        raise Refusal(f"{tree.path}: the Git entry has changed")

    def query(*arguments: str) -> str:
        with scratch.held_git_checkout(tree) as held:
            paths = held.child_paths()
            with paths.checked():
                result = subprocess.run(["git", "-C", str(paths.work_tree), "--no-optional-locks", *arguments],
                                        pass_fds=tuple(dict.fromkeys((*held.descriptors, *copies.COMMAND_LOCKS.get()))),
                                        env={**os.environ, **paths.environment()}, capture_output=True,
                                        text=True, check=False)
        if result.returncode:
            raise Refusal(result.stderr.strip() or f"{tree.path}: Git review failed")
        return result.stdout

    changes = query("status", "--porcelain=v1", "-z", "--untracked-files=normal")
    if lint_dir.use_supervisor():
        _ = _cleanup(tree.path, "work", changes=changes, unprotected="")
    elif changes:
        raise Refusal(f"{tree.path}: the checkout has uncommitted changes")
    head = query("rev-parse", "HEAD")
    if stat.S_ISREG(entries[".git"][2]):
        unprotected = query("rev-list", "-n1", "HEAD", "--not", "--branches", "--remotes")
        if lint_dir.use_supervisor():
            _ = _cleanup(tree.path, "work", changes=changes, unprotected=unprotected)
        elif unprotected:
            raise Refusal(f"{tree.path}: it has commits that are on no remote")
    else:
        # Legacy lint checkouts can also contain a standalone Git repository.
        reason = scratch.checked_repository_problem(tree)
        if reason is not None:
            raise Refusal(reason)
    return LintCheckoutReview(entries, head)


def _find_lint_registration(checkout: Path, worktrees: build_folders.AuthorizedRemovalParent,
                            common: build_folders.AuthorizedRemovalParent, opened: ExitStack,
                            saved_identity: object) -> LintRegistration | None:
    """Hold the Git registration that names this checkout or matches its saved identity."""
    registration = None
    for name in os.listdir(worktrees.directory):
        with ExitStack() as candidate:
            try:
                info = worktrees.check_entry(name)
                if not stat.S_ISDIR(info.st_mode):
                    continue
                entry = candidate.enter_context(worktrees.open_child(name, info))
                if lint_dir.use_supervisor():
                    if _selected_entry(entry, checkout, saved_identity, info, duplicate=registration is not None):
                        _ = opened.enter_context(candidate.pop_all())
                        registration = LintRegistration(name, info, entry, common)
                    continue
                saved = saved_identity == [info.st_dev, info.st_ino]
                try:
                    names_checkout = _registration_names_checkout(entry, checkout)
                except FileNotFoundError:
                    names_checkout = saved
                if not names_checkout:
                    if saved:
                        raise Refusal(f"{checkout}: the saved Git registration names a different checkout")
                    continue
            except FileNotFoundError:
                continue
            if registration is not None:
                raise Refusal(f"{checkout}: more than one Git registration names this checkout")
            _ = opened.enter_context(candidate.pop_all())
            registration = LintRegistration(name, info, entry, common)
    return registration


def _selected_entry(entry: build_folders.AuthorizedRemovalParent, checkout: Path, saved: object,
                    info: os.stat_result, *, duplicate: bool) -> bool:
    try:
        reference: object = {"named": {"path": str(_registration_path(entry)), "expected": str(checkout / ".git")}}
    except FileNotFoundError:
        reference = "missing"
    return _cleanup(checkout, "candidate", reference=reference, saved=saved, current=_identity(info), duplicate=duplicate)


def _registration_path(entry: build_folders.AuthorizedRemovalParent) -> Path:
    location = Path(entry.read_file("gitdir").rstrip("\n"))
    return Path(os.path.normpath(entry.path / location))


def _registration_names_checkout(entry: build_folders.AuthorizedRemovalParent, checkout: Path) -> bool:
    return _registration_path(entry) == checkout / ".git"


def _remove_lint_registration(checkout: Path, worktrees: build_folders.AuthorizedRemovalParent,
                              registration: LintRegistration, *, saved_identity: object) -> None:
    """Remove the checked Git registration without opening the checkout path."""
    name, info = registration.name, registration.identity
    entry = registration.entry

    def still_registered() -> bool:
        # The locked path check is part of the removal itself.
        try:
            return _registration_names_checkout(entry, checkout)
        except FileNotFoundError:
            return saved_identity == [info.st_dev, info.st_ino]

    with _hold_lint_busy_mark(entry):
        if not build_folders.remove_build_folder(worktrees.path / name, parent=worktrees, expected=info,
                                                 wait=False, transient_lock=True, prepare=still_registered):
            raise Refusal(f"{checkout}: Git registration could not be removed")


def _lint_checkout_info(parent: build_folders.AuthorizedRemovalParent) -> os.stat_result | None:
    try:
        return parent.check_entry("checkout")
    except FileNotFoundError:
        return None


def _review_lint_cargo(checkout: Path, parent: build_folders.AuthorizedRemovalParent,
                       discovered: tuple[scratch.SavedCargoOutput, ...] = ()) -> None:
    mark = scratch.cargo_removal_mark(checkout).name
    try:
        text = parent.read_file(mark)
    except FileNotFoundError:
        if not discovered:
            return
        cargo = discovered
    else:
        cargo = scratch.decode_cargo_removal(checkout, text, checked_parent=True)
    scratch.clean_cargo_outputs(checkout, cargo)


def _restored_lint_review(checkout: Path, tree: build_folders.AuthorizedRemovalParent,
                          info: os.stat_result, registration: LintRegistration | None) -> LintCheckoutReview | None:
    """Allow recovery only for the reviewed checkout with no new or changed entries."""
    with tree.enclosing_parent() as parent:
        try:
            raw = cast(object, json.loads(parent.read_file(scratch.removal_mark(checkout).name)))
        except FileNotFoundError:
            return None
    if not isinstance(raw, dict):
        raise ValueError(f"{checkout}: invalid removal intent")
    fields = cast(dict[str, object], raw)
    stage = build_folders.StagedRemoval.read(fields)
    if lint_dir.use_supervisor() and not _cleanup(checkout, "recovery", intent=fields, current=_identity(info)):
        return None
    saved = fields.get("reviewed_entries")
    if (stage is None or fields.get("registration_reviewed") is not True or not isinstance(saved, dict)
            or (stage.device, stage.inode) != (info.st_dev, info.st_ino)):
        return None
    files = fields.get("registration_files", [])
    if not isinstance(files, list) or not all(isinstance(name, str) for name in cast(list[object], files)):
        raise Refusal(f"{checkout}: invalid saved registration files")
    registration_files = tuple(cast(list[str], files))
    if registration is not None:
        expected = [registration.identity.st_dev, registration.identity.st_ino]
        if lint_dir.use_supervisor():
            _ = _cleanup(checkout, "registered", saved=fields.get("registration_identity"), current=expected, restoring=True)
        elif fields.get("registration_identity") != expected:
            raise Refusal(f"{checkout}: the Git registration changed after removal began")
        if registration.complete(registration_files):
            return None
    previous = cast(dict[str, object], saved)
    current = _lint_checkout_entries(tree)
    if lint_dir.use_supervisor():
        _ = _cleanup(checkout, "restore", saved=previous, entries=_review_entries(current))
        return LintCheckoutReview(current, "", registration_files)
    for name, identity in current.items():
        prior = previous.get(name)
        if not isinstance(prior, list):
            raise Refusal(f"{checkout}: entries changed after removal began")
        values = cast(list[object], prior)
        if (list(identity[:3]) if stat.S_ISDIR(identity[2]) else list(identity)) != values:
            raise Refusal(f"{checkout}: entries changed after removal began")
    return LintCheckoutReview(current, "", registration_files)


def _finish_lint_checkout(checkout: Path, parent: build_folders.AuthorizedRemovalParent,
                          clear_registration: Callable[[], None], *, recover_stage: bool = True) -> None:
    """Finish a checkout removal while the caller holds its lease."""
    mark = scratch.removal_mark(checkout).name
    cargo_mark = scratch.cargo_removal_mark(checkout).name
    if recover_stage:
        try:
            raw = cast(object, json.loads(parent.read_file(mark)))
        except FileNotFoundError:
            pass
        else:
            if not isinstance(raw, dict):
                raise ValueError(f"{checkout}: invalid removal intent")
            fields = cast(dict[str, object], raw)
            stage = build_folders.StagedRemoval.read(fields)
            prepare = None if fields.get("remove_registration_first") is False else clear_registration
            if stage is not None and not scratch.recover_removal_stage(checkout, stage, conf.read("scratch"), parent,
                                                                       prepare_staged=prepare):
                raise Refusal(f"{checkout}: could not recover the staged checkout")
    clear_registration()
    for name in (cargo_mark, mark):
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=parent.directory)


def remove_lint_dir(repo: Path, directory: Path, *, expected: os.stat_result | None = None) -> bool:
    """Remove the lint checkout and its registration through checked descriptors."""
    if not lint_dir.use_supervisor():
        return _remove_lint_dir(repo, directory, expected)
    try:
        with _rule_request.session():
            return _remove_lint_dir(repo, directory, expected)
    except (style_reader.ReaderError, OSError, ValueError) as error:
        return _kept_lint_dir(directory, error)


def _kept_lint_dir(directory: Path, error: Exception) -> bool:
    print(f"style_sync: kept {directory} for the next lint run; worktree registration: "
          + " ".join(str(error).splitlines()))
    return False


def _remove_lint_dir(repo: Path, directory: Path, expected: os.stat_result | None) -> bool:
    rust = lint_dir.use_supervisor()
    with ExitStack() as opened:
        try:
            authority = opened.enter_context(build_folders.authorized_removal_parent(directory))
            status = authority.check_entry(directory.name)
            if rust:
                if not _cleanup(directory, "folder", owner=status.st_uid, user=os.getuid(), directory=stat.S_ISDIR(status.st_mode),
                                expected=_identity(expected or status), current=_identity(status)):
                    return False
            elif expected is not None and not os.path.samestat(expected, status):
                return False
            if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid():
                return False
            parent = opened.enter_context(authority.open_child(directory.name, status))
            checkout = parent.path / "checkout"
            pending = scratch.read_checked_task_record(parent, scratch.removal_mark(checkout).name)
            if isinstance(pending, copy_record.UnreadableRecord):
                raise Refusal(pending.reason)
            saved_identity = (pending.fields.get("registration_identity")
                              if isinstance(pending, copy_record.Registered) else None)
            common_path = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            worktrees = None
            registration = None
            with suppress(FileNotFoundError):
                common_parent = opened.enter_context(build_folders.authorized_removal_parent(
                    common_path, root=common_path.parent))
                common = opened.enter_context(common_parent.open_child(
                    common_path.name, common_parent.check_entry(common_path.name)))
                worktrees = opened.enter_context(common.open_child("worktrees", common.check_entry("worktrees")))
                registration = _find_lint_registration(checkout, worktrees, common, opened, saved_identity)
            if rust and registration is not None:
                _ = _cleanup(checkout, "registered", saved=saved_identity, current=_identity(registration.identity), restoring=False)
            elif registration is not None and saved_identity not in (None, []):
                if saved_identity != [registration.identity.st_dev, registration.identity.st_ino]:
                    raise Refusal(f"{checkout}: the Git registration changed after removal began")
            before = _lint_checkout_info(parent)
            cargo: tuple[scratch.SavedCargoOutput, ...] = ()
            reviewed = None
            restoring = False
            checkout_review = None
            if before is not None and stat.S_ISDIR(before.st_mode):
                tree = opened.enter_context(parent.open_child(checkout.name, before))
                reviewed = _restored_lint_review(checkout, tree, before, registration)
                restoring = reviewed is not None
                if reviewed is None:
                    if tree.contains(".git") and stat.S_ISREG(tree.check_entry(".git").st_mode):
                        if registration is None:
                            raise Refusal(f"{checkout}: no matching Git registration")
                        checkout_review = registration.review(tree)
                    with (nullcontext() if checkout_review is None else scratch.review_checked_checkout(checkout_review)):
                        review = scratch.remove_folder(checkout, dry_run=True)
                        if isinstance(review, scratch.KeptFolder):
                            raise Refusal(review.reason)
                        cargo = scratch.discover_cargo_outputs(checkout)
                        reviewed = _review_lint_checkout(tree)

        except (Refusal, OSError, ValueError, scratch.ScratchError) as error:
            return _kept_lint_dir(directory, error)

        def prepare() -> bool:
            try:
                observed = authority.check_entry(directory.name)
                if not os.path.samestat(observed, status):
                    return False
                current = _lint_checkout_info(parent)
                if rust:
                    if not _cleanup(checkout, "stable", expected=_identity(status), current=_identity(observed),
                                    before=_checkout_fact(before), after=_checkout_fact(current)):
                        return False
                elif (current is None) != (before is None) or (
                        current is not None and before is not None and not os.path.samestat(before, current)):
                    return False

                registration_removed = False

                def clear_registration() -> None:
                    nonlocal registration_removed
                    if parent.contains(checkout.name):
                        raise Refusal(f"{checkout}: the checkout path is occupied")
                    if worktrees is not None and registration is not None and not registration_removed:
                        _remove_lint_registration(checkout, worktrees, registration, saved_identity=saved_identity)
                        registration_removed = True

                mark = scratch.removal_mark(checkout).name
                previous = None
                registration_files: tuple[str, ...] = ()
                remove_registration_first = False
                missing_alternates: set[Path] = set()
                other_sources = (registration.entry.path,) if registration is not None else ()
                scratch_settings = conf.read("scratch")

                def record_stage(staged: build_folders.CheckedRemovalTree) -> None:
                    nonlocal previous, registration_files, remove_registration_first
                    try:
                        previous = parent.read_file(mark)
                    except FileNotFoundError:
                        previous = None
                    if reviewed is None:
                        raise Refusal(f"{checkout}: no checkout review")
                    git_entry = reviewed.entries.get(".git")
                    remove_registration_first = git_entry is None or not stat.S_ISREG(git_entry[2])
                    entries = _review_entries(reviewed.entries)
                    registration_files = (reviewed.registration_files if restoring else
                                          () if registration is None else tuple(_lint_checkout_entries(registration.entry)))
                    stage = build_folders.StagedRemoval.from_tree(staged)
                    staged.write_intent(mark, {"task": "gate:folder-removal", **stage.fields(),
                                               "remove_registration_first": remove_registration_first,
                                               "reviewed_entries": entries,
                                               "registration_reviewed": restoring or registration is not None,
                                               "registration_files": registration_files,
                                               "registration_identity": [] if registration is None else
                                               [registration.identity.st_dev, registration.identity.st_ino]})

                def delete(staged: build_folders.CheckedRemovalTree) -> None:
                    scratch.require_unused_removal_stage(checkout, staged, scratch_settings,
                                                         known_missing=missing_alternates, other_sources=other_sources)
                    if not remove_registration_first:
                        staged.remove(repair_access=True)
                        return
                    try:
                        clear_registration()
                    except (OSError, Refusal):
                        if (not restoring and worktrees is not None and registration is not None
                                and registration.complete(registration_files) and worktrees.contains(registration.name)
                                and os.path.samestat(registration.identity, worktrees.check_entry(registration.name))):
                            if previous is None:
                                parent.unlink(mark)
                            else:
                                build_folders.write_checked_removal_text(parent, mark, previous)
                        raise
                    staged.remove(repair_access=True)

                if current is not None and stat.S_ISDIR(current.st_mode):
                    with (_hold_lint_busy_mark(parent), parent.open_child(checkout.name, current) as tree,
                          _hold_lint_busy_mark(tree)):
                        _review_lint_cargo(checkout, parent, cargo)

                        def review_again() -> bool:
                            if restoring:
                                confirmed = _restored_lint_review(checkout, tree, current, registration)
                            else:
                                if registration is not None and checkout_review is not None:
                                    _ = registration.review(tree)
                                with (nullcontext() if checkout_review is None
                                      else scratch.review_checked_checkout(checkout_review)):
                                    confirmed = _review_lint_checkout(tree)
                            if rust:
                                _ = _cleanup(checkout, "confirm", before=vars(reviewed) if reviewed else None,
                                             after=vars(confirmed) if confirmed else None)
                            elif confirmed != reviewed:
                                raise Refusal(f"{checkout}: the checkout changed after its first review")
                            with (nullcontext() if checkout_review is None
                                  else scratch.review_checked_checkout(checkout_review)):
                                state = scratch.borrow_lifetime(
                                    checkout, scratch_settings=scratch_settings,
                                    intent=scratch.RemovalIntentAccess.READ_ONLY,
                                    object_roots=(checkout, *other_sources),
                                    remember_missing_alternates=missing_alternates.update)
                            if not isinstance(state, scratch.Ended):
                                raise Refusal(state.why if isinstance(state, scratch.Live) else state.reason)
                            return True

                        def finish_checkout(path: Path) -> None:
                            _finish_lint_checkout(path, parent, clear_registration, recover_stage=False)

                        if not build_folders.remove_build_folder(checkout, parent=parent, expected=current,
                                                                 wait=False, repair_access=True, delete=delete,
                                                                 prepare=review_again, before_stage=record_stage,
                                                                 before_release=finish_checkout):
                            return False
                else:
                    with scratch.removal_lock(checkout, parent=parent) as idle:
                        if not idle:
                            return False
                        locked = _lint_checkout_info(parent)
                        if rust:
                            unlink = _cleanup(checkout, "unlink", before=_checkout_fact(current), locked=_checkout_fact(locked))
                            if unlink != (locked is not None):
                                return False
                        if locked is not None:
                            if (current is None or not os.path.samestat(current, locked)
                                    or not stat.S_ISLNK(locked.st_mode)):
                                raise Refusal(f"{checkout}: the checkout name is occupied")
                            os.unlink(checkout.name, dir_fd=parent.directory)
                        _review_lint_cargo(checkout, parent)
                        _finish_lint_checkout(checkout, parent, clear_registration)
                return True
            except (Refusal, OSError, ValueError, scratch.ScratchError) as error:
                return _kept_lint_dir(directory, error)

        return build_folders.remove_build_folder(directory, parent=authority, expected=status, prepare=prepare)


def remove_if_stale(directory: Path) -> None:
    # A link or another user's entry in a shared temp dir would aim the deletes below at its target.
    try:
        status = directory.lstat()
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid():
            return
        owner_record = OwnerRecord.read(directory)
        if lint_run_running(directory, owner_record):
            return
    except (OSError, ValueError):
        return
    try:
        # The sweep must close a failed session before it inspects the next folder.
        remove = _remove_lint_dir if _rule_request.in_setup() else remove_lint_dir
        if remove(owner_record.repo, directory, expected=status):
            print(f"style_sync: removed stale lint checkout {directory} (owner {owner_record.owner} not running)")
    except FileNotFoundError:
        # The keeper may finish cleanup while the sweep waits for the lock.
        if directory.exists():
            raise


def sweep_stale_lint_dirs() -> None:
    """Remove the dir and registration of each lint run that ended before its cleanup (SIGKILL, power loss).

    A dir without a readable owner record, or whose owner or verifier group runs, stays: a reused id
    keeps a dir, it never removes a running checkout. A failure prints one line and the run continues.
    """
    readers = ExitStack()
    try:
        for directory in sorted(lint_temp_parent().glob(f"{lint_prefix()}*")):
            try:
                if lint_dir.use_supervisor() and not _rule_request.in_setup():
                    readers.enter_context(_rule_request.session())
                remove_if_stale(directory)
            except Exception as error:
                with suppress(OSError, style_reader.ReaderError):
                    readers.close()
                print(f"style_sync: sweep {directory}: " + " ".join(str(error).splitlines()))
    finally:
        try:
            readers.close()
        except (OSError, style_reader.ReaderError) as error:
            print("style_sync: sweep: " + " ".join(str(error).splitlines()))


def gate_owner(repo: Path) -> str:
    """Use the registered style production, or the calling production."""
    from scripts.production import staff, unit_lookup

    standing = standing_style_production(repo)
    if not isinstance(standing, NoStyleProduction):
        return str(unit_lookup.doc_owner(standing.doc, staff.local_snapshot()).id)
    row = staff.local_snapshot().owner_of(staff.caller_identity())
    return str(row.id) if row is not None else copies.fallback_owner("style")


def lint(repo: Path, checkout: Path, tip: str) -> int:
    """Judge the requested commit, never a style branch with additional fixes."""
    tip = git(checkout, "rev-parse", "--verify", f"{tip}^{{commit}}")
    common_dir = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    if common_dir != Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve():
        raise Refusal("--repo and --checkout must belong to the same repository")
    sweep_stale_lint_dirs()
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        with _rule_request.session():
            return _workspace_lint(repo, checkout, tip, common_dir)
    return _workspace_lint(repo, checkout, tip, common_dir)


def _workspace_lint(repo: Path, checkout: Path, tip: str, common_dir: Path) -> int:
    with lint_session(common_dir, checkout.resolve(), tip, gate_owner(repo)) as session:
        result = verify_lint(session)
    print(result["output"], end="")
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        plan = _rule_request.read("lint_records", scope="workspace", repo=str(repo), tip=tip, **result)
        records = _tool_records(plan)
        target = style_reader.json_object(plan["target"])
        with style_ledger.open_ledger(repo) as ledger:
            for record, raw in zip(records, style_reader.json_list(plan["records"]), strict=True):
                inputs = style_reader.json_object(style_reader.json_object(raw)["inputs"])
                ledger.write_workspace_lint(target, record.tool, record.passed, dict(record.diagnostics), inputs)
        if notice := style_reader.json_text(plan["notice"]):
            print(notice)
        return style_reader.json_integer(plan["status"])
    rewritten = result["rewritten"]
    records = lint_records(result["output"], Path(result["checkout"]))
    if records:
        with style_ledger.open_ledger(repo) as ledger:
            for record in records:
                passed = record.passed and not rewritten
                ledger.lint_record(tip, record.tool, passed, dict(record.diagnostics))
    if rewritten:
        print("style_sync: lint rewrote the checked tree; no successful coverage recorded")
    return int(result["status"] != 0 or rewritten
               or not all(record.passed and not record.diagnostics for record in records))


def runner_value(action: str, name: str) -> str:
    result = subprocess.run(
        [str(PYTHON), str(SHOWRUNNERS), action, name],
        capture_output=True, text=True, check=False, timeout=10,
    )
    if result.returncode:
        raise Refusal(result.stderr.strip() or f"showrunners.py {action} exited {result.returncode}")
    return result.stdout.strip()


def handoff_notice(name: str, parent: str, checkpoint: str) -> HandoffDelivery:
    address = runner_value("address", parent)
    if not address:
        raise Refusal(f"no address for {parent}")
    result = subprocess.run(session_send.send_argv("--to", address, "--from", name,
        "--text", f"hand-off {checkpoint}",
        "--timeout", str(SEND_SECONDS), python_interpreter=PYTHON,
        urgent=False,
    ), capture_output=True, text=True, check=False, timeout=send_budget.seconds(SEND_SECONDS))
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        if outcome.header.outcome in {"queued", "kept"}:
            return "queued"
        if outcome.header.outcome in {"sent", "skipped", "replaced"}:
            return "sent"
    raise Refusal(f"send.py: {failure_detail(result)}")


@dataclass(frozen=True)
class WaitingUnitDirector:
    unit: str
    address: str


def director_address(directors: tuple[WaitingUnitDirector, ...], unit: str) -> str:
    addresses = [director.address for director in directors if director.unit == unit]
    if not addresses:
        raise Refusal("no live director")
    if len(addresses) != 1:
        raise Refusal(f"{len(addresses)} directors")
    return addresses[0]


def _waiting_directors(name: str) -> tuple[WaitingUnitDirector, ...]:
    try:
        result = subprocess.run(
            [str(PYTHON), str(ROSTER), "--json"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if result.returncode not in (0, 1):
            raise Refusal(result.stderr.strip() or f"roster.py exited {result.returncode}")
        payload = cast(object, json.loads(result.stdout))
        if not isinstance(payload, dict):
            raise Refusal("expected an object")
        entries = cast(dict[str, object], payload).get("entries")
        if not isinstance(entries, list):
            raise Refusal("expected entries list")
        directors: list[WaitingUnitDirector] = []
        for entry in cast(list[object], entries):
            if not isinstance(entry, dict):
                raise Refusal("invalid entry")
            fields = cast(dict[str, object], entry)
            if fields.get("role") != "unit director" or fields.get("production") != name:
                continue
            unit, address = fields.get("unit"), fields.get("address")
            if not isinstance(unit, str) or not isinstance(address, str):
                raise Refusal("invalid director unit or address")
            if address:
                directors.append(WaitingUnitDirector(unit, address))
        return tuple(directors)
    except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise Refusal("roster: " + " ".join(str(error).splitlines())) from error


def _wake_plan(ledger: style_ledger.Ledger, waits: tuple[style_ledger.SyncWait, ...],
               productions: tuple[ConfiguredStyleProduction, ...]) -> list[tuple[str, str, str]]:
    roster = [{"name": production.name, "units": [assignment.unit for assignment in production.config.assignments],
               "directors": [(director.unit, director.address) for director in _waiting_directors(production.name)]}
              for production in productions]
    units: list[dict[str, str]] = []
    for wait in waits:
        try:
            units.append({"unit": ledger.unit_name(wait.unit), "failure": ""})
        except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
            units.append({"unit": "", "failure": str(error)})
    return cast(list[tuple[str, str, str]], _sync_plan(ledger, wake=(units, roster)))


def wake_waiters(repo: Path, ticket_id: str) -> None:
    """Retry waiting directors after a merge, retaining undelivered wakes."""
    with style_ledger.open_ledger(repo) as ledger:
        waits = ledger.sync_waits()
        if not waits:
            return
        try:
            productions = sync_productions(repo)
        except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
            for wait in waits:
                print(f"style_ledger: wake {wait.unit}: " + " ".join(str(error).splitlines()))
            return
        if not productions:
            return
        try:
            plan: list[tuple[str, str, str]] | None = None
            directors: tuple[WaitingUnitDirector, ...] = ()
            if style_config.ticket_source() is style_config.ReaderSource.RUST:
                plan = _wake_plan(ledger, waits, productions)
            else:
                directors = tuple(director for production in productions for director in _waiting_directors(production.name)
                                  if director.unit in {assignment.unit for assignment in production.config.assignments})
        except Refusal as error:
            for wait in waits:
                print(f"style_ledger: wake {wait.unit}: {error}")
            return
        for index, wait in enumerate(waits):
            try:
                if plan is not None:
                    action, name, address = plan[index]
                    if action == "refuse":
                        raise Refusal(name)
                else:
                    unit = ledger.unit_name(wait.unit)
                    address = director_address(directors, unit)
                    name = next(production.name for production in productions
                                if unit in {assignment.unit for assignment in production.config.assignments})
                result = subprocess.run(session_send.send_argv("--to", address, "--from", name,
                    "--text", f"ticket {ticket_id} merged; refill.",
                    "--timeout", str(SEND_SECONDS), python_interpreter=PYTHON,
                    urgent=False,
                ), capture_output=True, text=True, check=False, timeout=send_budget.seconds(SEND_SECONDS))
                if result.returncode:
                    raise Refusal(f"send.py: {failure_detail(result)}")
            except (Refusal, OSError, ValueError, style_ledger.LedgerError, subprocess.TimeoutExpired) as error:
                print(f"style_ledger: wake {wait.unit}: " + " ".join(str(error).splitlines()))
                continue
            ledger.acknowledge_sync_wait(wait)


def _delivery_plan(ledger: style_ledger.Ledger, parent: str, selected: str = "") -> list[tuple[str, str]]:
    rows = [(row["checkpoint"], row["state"], row["sent_to"]) for row in ledger.pending_handoffs()
            if not selected or row["checkpoint"] == selected]
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        return cast(list[tuple[str, str]], _sync_plan(ledger, delivery=(parent, rows)))
    plan: list[tuple[str, str]] = []
    for checkpoint, state, sent_to in rows:
        action = "notice"
        if not parent:
            action = "root"
        elif state == "pending":
            action = "send"
        elif sent_to != parent:
            action = "reroute"
        plan.append((checkpoint, action))
    return plan


def _record_delivery(ledger: style_ledger.Ledger, checkpoint: str, parent: str, action: str) -> None:
    if action == "send":
        ledger.handoff_send(checkpoint, parent)
    elif action == "reroute":
        ledger.handoff_reroute(checkpoint, parent)


def replay_handoffs(ledger: style_ledger.Ledger, name: str, parent: str) -> int:
    failed = False
    for checkpoint, action in _delivery_plan(ledger, parent):
        if action == "root":
            print(f"root: merge {checkpoint[:7]} with --root-self")
            continue
        try:
            delivery = handoff_notice(name, parent, checkpoint)
        except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print("style_sync: hand-off: " + " ".join(str(error).splitlines()))
            failed = True
            continue
        if delivery == "queued":
            print(f"hand-off {checkpoint[:7]}: queued for {parent}")
        _record_delivery(ledger, checkpoint, parent, action)
    return int(failed)


def resume(repo: Path, name: str, branch_point: str, style_branch: str) -> int:
    productions = sync_productions(repo)
    production = next((production for production in productions if production.name == name
                       or name in {assignment.unit for assignment in production.config.assignments}), None)
    if production is not None:
        route = production.config.route
        branch_point, style_branch = route.branch_point, route.receiving_branch
    with style_ledger.open_ledger(repo) as ledger:
        for change in ledger.reconcile(branch_point, style_branch):
            print(change, flush=True)
        direct = production is not None and isinstance(production.config.route, style_config.ParentUnitRoute)
        replay = (_sync_plan(ledger, replay=direct)
                  if style_config.ticket_source() is style_config.ReaderSource.RUST else not direct)
        if not replay:
            return 0
        return replay_handoffs(ledger, name, runner_value("parent", name))


def send_handoff(repo: Path, name: str, checkpoint: str) -> int:
    with style_ledger.open_ledger(repo) as ledger:
        checkpoint = git(repo, "rev-parse", "--verify", f"{checkpoint}^{{commit}}")
        ledger.handoff_add(checkpoint)
        parent = runner_value("parent", name)
        root = (_sync_plan(ledger, delivery=(parent, [(checkpoint, "pending", "")])) == [[checkpoint, "root"]]
                if style_config.ticket_source() is style_config.ReaderSource.RUST else not parent)
        if root:
            print(f"root: merge {checkpoint[:7]} with --root-self")
            return 0
        try:
            delivery = handoff_notice(name, parent, checkpoint)
        except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print("style_sync: hand-off: " + " ".join(str(error).splitlines()))
            return 1
        if delivery == "queued":
            print(f"hand-off {checkpoint[:7]}: queued for {parent}")
        for identity, action in _delivery_plan(ledger, parent, checkpoint):
            _record_delivery(ledger, identity, parent, action)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    notice = commands.add_parser("notify")
    _ = notice.add_argument("--repo-dir", type=Path, required=True)
    _ = notice.add_argument("--branch", required=True)
    _ = notice.add_argument("--tip", required=True)
    run_lint = commands.add_parser("lint")
    _ = run_lint.add_argument("--repo", type=Path, required=True)
    _ = run_lint.add_argument("--checkout", type=Path, required=True)
    _ = run_lint.add_argument("--tip", required=True)
    own = commands.add_parser("own-handoff")
    _ = own.add_argument("--repo", type=Path, required=True)
    _ = own.add_argument("--tip", required=True)
    _ = own.add_argument("--style-branch", required=True)
    _ = own.add_argument("--unit", default="")
    replay = commands.add_parser("resume")
    handoff = commands.add_parser("send-handoff")
    wake = commands.add_parser("wake-waiters")
    _ = wake.add_argument("--repo", type=Path, required=True)
    _ = wake.add_argument("--ticket", required=True)
    for command in (replay, handoff):
        _ = command.add_argument("--repo", type=Path, required=True)
        _ = command.add_argument("--production", required=True)
    _ = replay.add_argument("--branch-point", required=True)
    _ = replay.add_argument("--style-branch", required=True)
    _ = handoff.add_argument("--checkpoint", required=True)
    args = parser.parse_args(argv)
    if cast(str, args.command) == "notify":
        notify(cast(Path, args.repo_dir), cast(str, args.branch), cast(str, args.tip))
        return 0
    try:
        if cast(str, args.command) == "own-handoff":
            return own_handoff(cast(Path, args.repo), cast(str, args.tip), cast(str, args.style_branch), cast(str, args.unit))
        if cast(str, args.command) == "wake-waiters":
            wake_waiters(cast(Path, args.repo), cast(str, args.ticket))
            return 0
        if cast(str, args.command) == "resume":
            return resume(cast(Path, args.repo), cast(str, args.production),
                          cast(str, args.branch_point), cast(str, args.style_branch))
        if cast(str, args.command) == "send-handoff":
            return send_handoff(cast(Path, args.repo), cast(str, args.production), cast(str, args.checkpoint))
        return lint(cast(Path, args.repo), cast(Path, args.checkout), cast(str, args.tip))
    except (copies.CopyError, Refusal, style_ledger.LedgerError, rule_catalog.RuleValidationError,
            scratch.ScratchError, style_reader.ReaderError, OSError, sqlite3.Error, ValueError, subprocess.TimeoutExpired) as error:
        print("style_sync: " + " ".join(str(error).splitlines()), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
