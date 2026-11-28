#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Print a short link for deleting merged branches from the local origin."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import html
import json
import re
import secrets
import subprocess
import sys
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from collections.abc import Callable
from typing import Literal, NotRequired, TypedDict, cast
from urllib.parse import parse_qs, urlencode, urlsplit

from scripts.lib import build_folders
from scripts.direct import plan_history
from scripts.agents import remote
from scripts.lib import atomic_file, file_lock, origin_deletion, unit_runs
from scripts.production import session_staff, staff
from scripts.production.production_doc import Refusal, production_field
from scripts.review_links import change_page, page_frame, review_link
from scripts.review_links import staff_names

MANIFEST = ".review-link-branches.json"
PAGE_NAME = "branches.html"
KEPT = ".branch-page-kept.json"
USED = ".review-link-branches.used"
DELETE_ITEM = "branches"


@dataclass(frozen=True)
class ActiveUnitBranch:
    branch: str
    state: Literal["active"] = field(default="active", init=False)


@dataclass(frozen=True)
class InactiveUnit:
    state: Literal["not active"] = field(default="not active", init=False)


@dataclass(frozen=True)
class MergedUnitBranch:
    name: str
    unit: str
    tip: str
    commit_date: str
    merge: str
    merge_date: str
    unit_status: ActiveUnitBranch | InactiveUnit
    section: Literal["unit"] = field(default="unit", init=False)


@dataclass(frozen=True)
class MergedUnownedHead:
    name: str
    tip: str
    commit_date: str


@dataclass(frozen=True)
class MergedUnownedBranch:
    name: str
    tip: str
    commit_date: str
    merge: str
    merge_date: str
    section: Literal["unowned"] = field(default="unowned", init=False)


@dataclass(frozen=True)
class BranchListing:
    rows: tuple[MergedUnitBranch | MergedUnownedBranch, ...]
    unowned_total: int


@dataclass(frozen=True)
class UnavailableBranchRow:
    position: int
    saved: object


@dataclass(frozen=True)
class BranchPage:
    repository: Path
    rows: tuple[MergedUnitBranch | MergedUnownedBranch, ...]
    token: str
    publisher: staff.StaffId
    folder: Path
    unowned_total: int = 0
    unavailable: tuple[UnavailableBranchRow, ...] = ()
    kept_unavailable: bool = False


@dataclass(frozen=True)
class DeleteResult:
    name: str
    tip: str
    result: origin_deletion.Deleted | origin_deletion.Absent | origin_deletion.Kept

    @property
    def message(self) -> str:
        if isinstance(self.result, origin_deletion.Kept):
            return f"kept: {self.result.reason}"
        return "deleted" if isinstance(self.result, origin_deletion.Deleted) else "already absent"

    @property
    def deleted(self) -> bool:
        return not isinstance(self.result, origin_deletion.Kept)


@dataclass(frozen=True)
class BranchDeletion:
    page: BranchPage
    selected: tuple[str, ...]
    kept_unowned: frozenset[str] = frozenset()


type BranchDeleteState = Literal["deleted", "absent", "kept", "unknown"]


class BranchDeleteFact(TypedDict):
    name: str
    tip: str
    result: BranchDeleteState
    reason: str
    cause: NotRequired[str]


@dataclass(frozen=True)
class BranchDeletionProof:
    page_slug: str
    attempt: str
    results: tuple[BranchDeleteFact, ...]

    def kept(self) -> tuple[BranchDeleteFact, ...]:
        """Give the branch names and exact server reasons for Bug evidence."""
        return tuple(result for result in self.results if result["result"] == "kept")

    def causes(self) -> tuple[str, ...]:
        """Give the server reasons for the Bug cause keys."""
        return tuple(dict.fromkeys(branch_cause(fact) for fact in self.kept()))

    def outcome(self, *, can_retry: bool) -> change_page.NativePageReceipt:
        if any(result["result"] == "unknown" for result in self.results):
            return {"outcome": "unknown"}
        if not self.results:
            return {"outcome": "refused", "reason": "No branches were selected.", "retry": "none"}
        kept = self.kept()
        removed = sum(result["result"] == "deleted" for result in self.results)
        if removed == len(self.results):
            return {"outcome": "saved", "words_saved": False}
        details = [f"{removed} of {len(self.results)} branches deleted."]
        details.extend(f'{result["name"]} was already absent.' for result in self.results if result["result"] == "absent")
        details.extend(f'{result["name"]} was kept: {branch_cause(result)}' for result in kept)
        return {"outcome": "refused", "reason": " ".join(details), "retry": "save" if can_retry else "none"}


@dataclass(frozen=True)
class BranchDeleteRetry:
    path: str
    body: str


@dataclass(frozen=True)
class PublishedBranchPage:
    url: str
    page: BranchPage


class PageSubmitted(ValueError):
    """An older marker has no address for the next branch page."""


@dataclass(frozen=True)
class FormerUnit:
    name: str
    worktree: Path
    branch: str


@dataclass(frozen=True)
class LatestUnitBranch:
    started_at: float
    branch: str


@dataclass(frozen=True)
class UnitBranchEvidence:
    units: dict[str, str]
    latest_by_owner: dict[staff.StaffId, LatestUnitBranch]


class RepositoryScope:
    """Identify this origin and its recorded local worktrees."""

    def __init__(self, repository: Path) -> None:
        self.common: str = git_text(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.origin: str = git_text(repository, "remote", "get-url", "origin")
        self.registered: dict[Path, str] = {}
        worktree = repository
        for field in git_text(repository, "worktree", "list", "--porcelain", "-z").split("\0"):
            if field.startswith("worktree "):
                worktree = Path(field.removeprefix("worktree "))
            elif field.startswith("branch refs/heads/"):
                self.registered[worktree] = field.removeprefix("branch refs/heads/")
        self.former_worktrees: set[Path] = set()
        self.matches: dict[Path, bool] = {}

    def contains(self, worktree: Path) -> bool:
        worktree = worktree.expanduser().resolve()
        if worktree in self.matches:
            return self.matches[worktree]
        common = git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common.returncode == 0:
            origin = git(worktree, "remote", "get-url", "origin")
            matches = (common.stdout.strip() == self.common
                       or (origin.returncode == 0 and origin.stdout.strip() == self.origin))
        else:
            matches = worktree in self.registered or worktree in self.former_worktrees
        self.matches[worktree] = matches
        return matches


def git(repository: Path, *arguments: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repository), *arguments],
                          capture_output=True, text=True, check=False, timeout=timeout)


def git_text(repository: Path, *arguments: str) -> str:
    result = git(repository, *arguments)
    result.check_returncode()
    return result.stdout.strip()


def history_roots() -> tuple[Path, ...]:
    """Read both history names when a migration leaves records in both folders."""
    if unit_runs.environ("HISTORY_DIR"):
        return (unit_runs.history_root(),)
    state = unit_runs.state_dir()
    return tuple(dict.fromkeys((unit_runs.history_root(), state / unit_runs.HISTORY_NAME,
                                state / unit_runs.FORMER_HISTORY_NAME)))


def former_units(repository: Path, scope: RepositoryScope,
                 live_documents: tuple[str, ...]) -> tuple[FormerUnit, ...]:
    """Read former staff rows from the production documents' retained Units tables."""
    found = git(repository, "grep", "-l", "^## Units", "refs/remotes/origin/main", "--", "docs/plans")
    if found.returncode != 1:
        found.check_returncode()
    documents = (*(git_text(repository, "show", source) for source in found.stdout.splitlines()), *live_documents)
    units: list[FormerUnit] = []
    for document in documents:
        lines = document.splitlines()
        if not scope.contains(Path(production_field(lines, "Repository"))):
            continue
        in_units = False
        columns: list[str] = []
        for line in lines:
            if line.startswith("## "):
                in_units = line == "## Units"
                columns = []
            if not in_units or not line.startswith("|"):
                continue
            cells = [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]
            if not columns:
                columns = cells
                continue
            row = dict(zip(columns, cells))
            name, tree, branch = (row.get(key, "") for key in ("Unit", "Worktree", "Branch"))
            machine = row.get("Machine", remote.local_machine())
            if (machine == "natedev" and name and branch and branch != "—"
                    and tree.startswith("/")):
                units.append(FormerUnit(name, Path(tree).resolve(), branch))
    scope.former_worktrees.update(unit.worktree for unit in units)
    return tuple(units)


def recorded_branches(record: staff.StaffSnapshot, roots: tuple[Path, ...],
                      resolver: session_staff.RowResolver, scope: RepositoryScope,
                      former: tuple[FormerUnit, ...]) -> UnitBranchEvidence:
    """Join run branches to current staff or to the former staff worktree."""
    branches = {unit.branch: unit.name for unit in former if scope.contains(unit.worktree)}
    by_worktree = {unit.worktree: unit for unit in former}
    branch_started: dict[str, float] = {}
    latest: dict[staff.StaffId, LatestUnitBranch] = {}
    for root in roots:
        for path in sorted((root / "runs").glob("*.jsonl")):
            event = plan_history.run_started_event(path)
            if event is None:
                continue
            if event.get("skill") not in ("unit-history", "plan-delegate"):
                continue
            try:
                owner = unit_runs.run_owner(event, record)
            except staff.StaffUnreadable:
                owner = unit_runs.RunOwnerUnrecorded("the owner left staff")
            branch = event.get("branch")
            if not isinstance(branch, str) or not branch:
                continue
            stamp = event.get("run_started_at", event.get("timestamp_epoch", 0))
            started = float(stamp) if isinstance(stamp, (int, float)) else 0.0
            if isinstance(owner, staff.StaffRow):
                if owner.id not in latest or started > latest[owner.id].started_at:
                    latest[owner.id] = LatestUnitBranch(started, branch)
            directory = event.get("working_dir", event.get("worktree", ""))
            if isinstance(directory, str) and Path(directory).is_absolute():
                worktree = Path(directory).resolve()
            elif isinstance(owner, staff.StaffRow) and isinstance(owner.worktree, (staff.PresentWorktree, staff.RemovedWorktree)):
                worktree = owner.worktree.path
            else:
                continue
            if not scope.contains(worktree):
                continue
            if branch in branch_started and started <= branch_started[branch]:
                continue
            if (isinstance(owner, staff.StaffRow) and owner.kind == "unit"
                    and staff.worktree_machine(owner) == "natedev"):
                branches[branch] = owner.name
                branch_started[branch] = started
            elif isinstance(owner, unit_runs.RunOwnerUnrecorded) and worktree in by_worktree:
                branches[branch] = by_worktree[worktree].name
                branch_started[branch] = started
    for row in record.find(kind="unit"):
        if (isinstance(row.worktree, staff.RemovedWorktree) and row.worktree.machine == "natedev"
                and scope.contains(row.worktree.path)):
            branch = resolver.unit_branch(row)
            if isinstance(branch, session_staff.Branch):
                branches[branch.name] = row.name
    return UnitBranchEvidence(branches, latest)


@dataclass(frozen=True)
class MainHistory:
    """Each commit that origin main holds, with its commit date and its first mainline commit."""
    dates: dict[str, str]
    merges: dict[str, str]


def main_history(repository: Path, main: str) -> MainHistory:
    """Read the graph of main in one git call, so no branch costs a git call of its own."""
    dates: dict[str, str] = {}
    parents: dict[str, list[str]] = {}
    for line in git_text(repository, "log", "--format=%H %cI %P", main).splitlines():
        commit, date, *above = line.split()
        dates[commit] = date
        parents[commit] = above
    mainline = [main]
    while parents[mainline[-1]]:
        mainline.append(parents[mainline[-1]][0])
    # The oldest mainline commit takes each commit it holds; a newer one takes only the rest.
    merges: dict[str, str] = {}
    for merge in reversed(mainline):
        pending = [merge]
        while pending:
            commit = pending.pop()
            if commit not in merges:
                merges[commit] = merge
                pending.extend(parents[commit])
    return MainHistory(dates, merges)


def kept_branches() -> set[str]:
    path = review_link.review_root() / KEPT
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()
    if not isinstance(value, list) or not all(isinstance(name, str) and name for name in cast(list[object], value)):
        raise ValueError("invalid kept branch list")
    return set(cast(list[str], value))


def production_branches(resolver: session_staff.RowResolver, scope: RepositoryScope) -> tuple[set[str], tuple[str, ...]]:
    """Read protected branches and enrolled unit tables from staff documents."""
    from scripts.production.production_doc import EnrolledPaths, ProductionPathsError, resolve_production_paths

    protected: set[str] = {"main"}
    live_documents: list[str] = []
    for row in resolver.record.rows:
        if row.kind != "showrunner" or not isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
            continue
        document = resolver.production_doc(row)
        if not isinstance(document, session_staff.ProductionDoc):
            raise ValueError(f"{row.name}: cannot read the production: {document.reason}")
        protected.add(production_field(document.text.splitlines(), "Merge branch"))
        if isinstance(row.doc, staff.LiveDoc) and row.doc.machine == remote.local_machine():
            try:
                paths = resolve_production_paths(row.doc.path)
            except ProductionPathsError as error:
                raise ValueError(str(error)) from error
            if isinstance(paths, EnrolledPaths) and scope.contains(paths.integration):
                live_documents.append(document.text)
    return protected, tuple(live_documents)


def list_branches(repository: Path, record: staff.StaffSnapshot,
                  roots: tuple[Path, ...]) -> BranchListing:
    """Fetch origin's graph once without changing any branch on origin."""
    _ = git_text(repository, "fetch", "--no-write-fetch-head", "-q", "origin")
    scope = RepositoryScope(repository)
    resolver = session_staff.RowResolver(record)
    protected, live_documents = production_branches(resolver, scope)
    former = former_units(repository, scope, live_documents)
    recorded = recorded_branches(record, roots, resolver, scope, former)
    active_branches: dict[str, ActiveUnitBranch] = {}
    for row in record.rows:
        # A producer's worktree is its launch folder; it holds no branch of this repository.
        if row.kind != "producer" and isinstance(row.worktree, staff.PresentWorktree):
            tree = row.worktree
            if tree.machine == "natedev" and tree.path in scope.registered:
                active_branch = scope.registered[tree.path]
            else:
                branch = resolver.unit_branch(row)
                if not isinstance(branch, session_staff.Branch):
                    if row.id not in recorded.latest_by_owner:
                        raise ValueError(f"{row.name}: cannot read the active branch: {branch.reason}")
                    active_branch = recorded.latest_by_owner[row.id].branch
                else:
                    active_branch = branch.name
            protected.add(active_branch)
            active_branches[row.name] = ActiveUnitBranch(active_branch)
    heads = {ref.removeprefix("refs/heads/"): tip for line in
             git_text(repository, "ls-remote", "--heads", "origin").splitlines()
             for tip, ref in [line.split()]}
    main = heads.get("main", "")
    if not main:
        raise ValueError("origin has no main branch")
    history = main_history(repository, main)
    rows: list[MergedUnitBranch | MergedUnownedBranch] = []
    unowned: list[MergedUnownedHead] = []
    kept = kept_branches()
    for name in sorted(heads.keys() - protected):
        if name not in recorded.units and name in kept:
            continue
        tip = heads[name]
        if tip not in history.merges:
            continue
        commit_date = history.dates[tip]
        if name in recorded.units:
            unit = recorded.units[name]
            merge = history.merges[tip]
            rows.append(MergedUnitBranch(name, unit, tip, commit_date, merge, history.dates[merge],
                                         active_branches.get(unit, InactiveUnit())))
        else:
            unowned.append(MergedUnownedHead(name, tip, commit_date))
    unowned.sort(key=lambda row: (datetime.fromisoformat(row.commit_date), row.name))
    for head in unowned[:10]:
        merge = history.merges[head.tip]
        rows.append(MergedUnownedBranch(head.name, head.tip, head.commit_date, merge, history.dates[merge]))
    return BranchListing(tuple(rows), len(unowned))


def read_branch_row(raw: object) -> MergedUnitBranch | MergedUnownedBranch:
    if not isinstance(raw, dict):
        raise ValueError("Invalid branch row.")
    row = cast(dict[str, object], raw)
    common = ("name", "tip", "commit_date", "merge", "merge_date")
    keys = common if row.get("section") == "unowned" else (*common, "unit")
    expected = {*keys, "section"}
    if row.get("section") == "unit":
        expected.add("unit_status")
    if set(row) != expected or not all(isinstance(row[key], str) and row[key] for key in keys):
        raise ValueError("Invalid branch row.")
    name, tip, commit_date, merge, merge_date = (cast(str, row[key]) for key in common)
    _ = datetime.fromisoformat(commit_date) <= datetime.fromisoformat(merge_date)
    if row["section"] == "unowned":
        return MergedUnownedBranch(name, tip, commit_date, merge, merge_date)
    if row["section"] != "unit" or not isinstance(row["unit_status"], dict):
        raise ValueError("Invalid unit status.")
    status = cast(dict[str, object], row["unit_status"])
    if status == {"state": "not active"}:
        unit_status = InactiveUnit()
    elif (set(status) == {"state", "branch"} and status["state"] == "active"
          and isinstance(status["branch"], str) and status["branch"]):
        unit_status = ActiveUnitBranch(status["branch"])
    else:
        raise ValueError("Invalid unit status.")
    return MergedUnitBranch(name, cast(str, row["unit"]), tip, commit_date, merge, merge_date, unit_status)


def page_at(root: Path, request_path: str, *, allow_unavailable_rows: bool = False) -> BranchPage:
    """Read a branch manifest. Only a listing can omit damaged rows."""
    match = re.fullmatch(r"/([a-z0-9]{6})/branches\.html", urlsplit(request_path).path)
    if match is None:
        raise FileNotFoundError("not a branch page")
    folder = current_folder(root, match[1])
    manifest = folder / MANIFEST
    if manifest.is_symlink():
        raise ValueError("not a regular branch manifest")
    value = cast(object, json.loads(manifest.read_text(encoding="utf-8")))
    if not isinstance(value, dict):
        raise ValueError("invalid branch manifest")
    fields = cast(dict[str, object], value)
    repository, token, raw_rows, unowned_total, publisher = (fields.get(key) for key in
                                                 ("repository", "token", "rows", "unowned_total", "publisher"))
    if not (set(fields) == {"repository", "token", "rows", "unowned_total", "publisher"}
            and isinstance(publisher, str) and publisher
            and type(unowned_total) is int and unowned_total >= 0
            and isinstance(repository, str) and Path(repository).is_absolute()
            and isinstance(token, str) and token and isinstance(raw_rows, list)):
        raise ValueError("invalid branch manifest")
    rows: list[MergedUnitBranch | MergedUnownedBranch] = []
    unavailable: list[UnavailableBranchRow] = []
    for position, raw in enumerate(cast(list[object], raw_rows), 1):
        try:
            rows.append(read_branch_row(raw))
        except (ValueError, TypeError, KeyError) as error:
            if not allow_unavailable_rows:
                raise ValueError(f"Cannot read {MANIFEST} row {position}.") from error
            unavailable.append(UnavailableBranchRow(position, raw))
    unowned_count = sum(isinstance(row, MergedUnownedBranch) for row in rows)
    if unowned_count > 10 or unowned_count > unowned_total:
        raise ValueError("invalid no-owner branch count")
    try:
        kept = kept_branches()
    except (OSError, ValueError, RecursionError):
        return BranchPage(Path(repository), tuple(rows), token, staff.StaffId(publisher), folder,
                          unowned_total, tuple(unavailable), kept_unavailable=True)
    available = tuple(row for row in rows if not isinstance(row, MergedUnownedBranch) or row.name not in kept)
    return BranchPage(Path(repository), available, token, staff.StaffId(publisher), folder,
                      unowned_total - (len(rows) - len(available)), tuple(unavailable))


def current_folder(root: Path, slug: str) -> Path:
    seen: set[str] = set()
    while slug not in seen:
        seen.add(slug)
        folder = root / slug
        marker = folder / USED
        if folder.is_symlink() or marker.is_symlink():
            raise ValueError("not a regular branch page")
        try:
            successor = marker.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            if len(seen) > 1 and not (folder / MANIFEST).is_file():
                raise ValueError("The current branch list is unavailable.") from None
            return folder
        if successor == "submitted":
            raise PageSubmitted()
        if not re.fullmatch(r"[a-z0-9]{6}", successor):
            raise ValueError("invalid next branch page")
        slug = successor
    raise ValueError("branch pages form a loop")


def render_date(value: str, date_class: str) -> str:
    return f'<strong class="{date_class}">{html.escape(value[:10])}</strong>{html.escape(value[10:])}'


def branch_heading(failure: str) -> str:
    return '<h1>Branches to delete</h1>' + page_frame.action_failure("branch-failure", failure)


def unavailable_page() -> bytes:
    return change_page.document(branch_heading("This branch page is not available.") + '<p><a href="">Retry</a></p>',
                                "Branches to delete")


def empty_page(failure: str = "") -> bytes:
    return change_page.document(branch_heading(failure) + "<p>No branches are available to delete.</p>",
                                "Branches to delete")


def render(page: BranchPage, *, failure: str = "", action: str = "") -> bytes:
    unreadable = ', '.join(str(row.position) for row in page.unavailable)
    notice = (f'<p role="status">Unavailable branch rows in {MANIFEST} · {unreadable}. '
              + '<a href="">Retry</a></p>') if unreadable else ''
    if page.kept_unavailable:
        notice += f'<p role="status">Cannot read {KEPT}. <a href="">Retry</a></p>'
    if not page.rows:
        return (change_page.document(branch_heading(failure) + notice, "Branches to delete") if notice
                else empty_page(failure))
    names = staff_names.read()
    unit_label = names.role_label("unit", "Unit:")
    unit_rows: list[str] = []
    unowned_rows: list[str] = []
    for row in page.rows:
        name = html.escape(row.name, quote=True)
        owner = ""
        if isinstance(row, MergedUnitBranch):
            unit_status = (f"active, now on branch {html.escape(row.unit_status.branch)}"
                           if isinstance(row.unit_status, ActiveUnitBranch) else "not active")
            owner = f"{unit_label} {names.html(row.unit)} — {unit_status}\n"
        rows = unit_rows if isinstance(row, MergedUnitBranch) else unowned_rows
        dates_in_order = datetime.fromisoformat(row.commit_date) <= datetime.fromisoformat(row.merge_date)
        date_class = "date-in-order" if dates_in_order else "date-out-of-order"
        rows.append(f'''<section><label><input type="checkbox" name="branch" value="{name}" checked>
<strong>{name}</strong></label><p>{owner}Last commit: {render_date(row.commit_date, date_class)}
Merged into main: {html.escape(row.merge[:12])} · {render_date(row.merge_date, date_class)}</p></section>''')
    content = branch_heading(failure) + notice
    action_attribute = f' action="{html.escape(action, quote=True)}"' if action else ""
    unowned_heading = f"Merged, no owner recorded ({len(unowned_rows)} of {page.unowned_total})"
    disabled = " disabled" if page.unavailable or page.kept_unavailable else ""
    content += f'''<p>Clear each branch that you want to keep.</p>
<form method="post"{action_attribute}><input type="hidden" name="token" value="{html.escape(page.token, quote=True)}">
{"".join(unit_rows)}<h2>{unowned_heading}</h2>{"".join(unowned_rows)}<button{disabled}>Delete</button></form>'''
    styles = b"""
:root{--date-in-order:#166534;--date-out-of-order:#b91c1c}
@media(prefers-color-scheme:dark){:root{--date-in-order:#86efac;--date-out-of-order:#fca5a5}}
.date-in-order{color:var(--date-in-order)}
.date-out-of-order{color:var(--date-out-of-order)}
"""
    return change_page.document(content, "Branches to delete").replace(b"</style>", styles + b"</style>", 1)


type BranchDeletionReceipt = (BranchDeletionProof | change_page.NativeWriteUnconfirmed
                              | change_page.NativeWritePending | change_page.NativeWriteRefused)


def deletion_evidence_path(receipts: change_page.NativePageWrites, key: change_page.NativeRequestKey) -> Path:
    return receipts.path(key).with_suffix(".branches.json")


def read_deletion(receipts: change_page.NativePageWrites, key: change_page.NativeRequestKey) -> BranchDeletionReceipt:
    """Read the exact Branches proof without writing or sending."""
    fields, active = receipts.read_fields(key)
    match fields.get("outcome"):
        case "missing":
            return {"outcome": "missing"}
        case "pending" if active:
            return {"outcome": "pending"}
        case "pending":
            try:
                native = cast(object, json.loads(deletion_evidence_path(receipts, key).read_text(encoding="utf-8")))
            except (OSError, ValueError):
                return {"outcome": "unknown"}
            if not isinstance(native, dict):
                return {"outcome": "unknown"}
            fields = cast(dict[str, object], native)
        case "refused" if isinstance(reason := fields.get("reason"), str):
            retry = "save" if fields.get("retry") == "save" else "none"
            return {"outcome": "refused", "reason": reason, "retry": retry}
        case _:
            pass
    page_slug, attempt, results = (fields.get(name) for name in ("branch_page", "branch_attempt", "branch_results"))
    if not (isinstance(page_slug, str) and re.fullmatch(r"[a-z0-9]{6}", page_slug)
            and isinstance(attempt, str) and re.fullmatch(r"[0-9a-f]{32}", attempt)
            and isinstance(results, list)):
        return {"outcome": "unknown"}
    facts: list[BranchDeleteFact] = []
    names: set[str] = set()
    for raw in cast(list[object], results):
        if not isinstance(raw, dict):
            return {"outcome": "unknown"}
        fact = cast(dict[str, object], raw)
        name, tip, result, reason, cause = (fact.get(key) for key in ("name", "tip", "result", "reason", "cause"))
        if not (isinstance(name, str) and name and name not in names and isinstance(tip, str)
                and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", tip)
                and result in ("deleted", "absent", "kept", "unknown") and isinstance(reason, str)
                and (reason != "") == (result == "kept")
                and (cause is None or (result == "kept" and isinstance(cause, str) and cause))):
            return {"outcome": "unknown"}
        names.add(name)
        checked: BranchDeleteFact = {"name": name, "tip": tip, "result": result, "reason": reason}
        if isinstance(cause, str):
            checked["cause"] = cause
        facts.append(checked)
    return BranchDeletionProof(page_slug, attempt, tuple(facts))


def read_receipt(receipts: change_page.NativePageWrites, item: str,
                 key: change_page.NativeRequestKey) -> change_page.NativePageReceipt:
    if item != DELETE_ITEM:
        return {"outcome": "unknown"}
    proof = read_deletion(receipts, key)
    if not isinstance(proof, BranchDeletionProof):
        return proof
    try:
        page = page_at(receipts.folder.parent, f"/{proof.page_slug}/{PAGE_NAME}")
        can_retry = bool(retry_branches(page, proof))
    except (OSError, ValueError):
        can_retry = False
    return proof.outcome(can_retry=can_retry)


def retry_branches(page: BranchPage, proof: BranchDeletionProof) -> tuple[str, ...]:
    kept = proof.kept()
    if not kept or any(fact["result"] == "unknown" for fact in proof.results):
        raise ValueError("The branch deletion has no confirmed retry.")
    try:
        current = page_at(page.folder.parent, f"/{proof.page_slug}/{PAGE_NAME}")
    except (ValueError, OSError):
        raise ValueError("The branch list changed. Review the current list.") from None
    require_deletable_manifest(current)
    tips = {row.name: row.tip for row in page.rows}
    if (current.folder.name == proof.page_slug or current.folder != page.folder or current.token != page.token
            or any(tips.get(fact["name"]) != fact["tip"] for fact in kept)):
        raise ValueError("The branch list changed. Review the current list.")
    require_publisher(page)
    return tuple(fact["name"] for fact in kept)


def require_publisher(page: BranchPage) -> None:
    if staff.snapshot().by_id(page.publisher) is None:
        raise ValueError(f"no staff record for publisher {page.publisher}")


def require_deletable_manifest(page: BranchPage) -> None:
    if page.unavailable:
        raise ValueError(f"Cannot read all rows in {MANIFEST}. Retry before deleting branches.")
    if page.kept_unavailable:
        raise ValueError(f"Cannot read {KEPT}. Retry before deleting branches.")


def retry_form(page: BranchPage, receipts: change_page.NativePageWrites,
               key: change_page.NativeRequestKey) -> BranchDeleteRetry:
    proof = read_deletion(receipts, key)
    if not isinstance(proof, BranchDeletionProof):
        raise ValueError("The branch deletion has no confirmed retry.")
    selected = retry_branches(page, proof)
    return BranchDeleteRetry(f"/{page.folder.name}/{PAGE_NAME}",
                             urlencode({"token": f"{page.token}:{key}", "branch": selected}, doseq=True))


def submit(page: BranchPage, body: str, *, receipt: change_page.NativePageWrite | None = None,
           attempt: str = "") -> BranchDeletion:
    fields = parse_qs(body, keep_blank_values=True)
    tokens = fields.get("token", [])
    if len(tokens) != 1:
        raise ValueError("invalid branch form token")
    token, separator, prior_key = tokens[0].partition(":")
    if token != page.token or (separator and not prior_key):
        raise ValueError("invalid branch form token")
    if receipt is not None:
        receipt.authorize()
    require_deletable_manifest(page)
    selected = tuple(dict.fromkeys(fields.get("branch", [])))
    listed = {row.name: row for row in page.rows}
    if any(name not in listed for name in selected):
        raise ValueError("the selection contains a branch outside this page")
    if prior_key:
        if receipt is None or not re.fullmatch(r"[0-9a-f]{64}", prior_key):
            raise ValueError("The branch retry has no valid attempt.")
        proof = read_deletion(receipt.receipts, change_page.NativeRequestKey(prior_key))
        if not isinstance(proof, BranchDeletionProof) or proof.attempt == attempt:
            raise ValueError("The branch retry requires a new attempt and a confirmed receipt.")
        if selected != retry_branches(page, proof):
            raise ValueError("The branch retry must contain only the kept branches.")
    else:
        require_publisher(page)
    if receipt is not None:
        receipt.start()
    if prior_key:
        return BranchDeletion(page, selected)
    unchecked = frozenset(row.name for row in page.rows
                          if isinstance(row, MergedUnownedBranch) and row.name not in selected)
    if unchecked:
        root = review_link.review_root()
        root.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(root / (KEPT + ".lock")):
            kept = kept_branches() | unchecked
            atomic_file.write_bytes_atomic(root / KEPT, json.dumps(sorted(kept)).encode("utf-8"), mode=0o600)
    return BranchDeletion(page, selected, unchecked)


def delete_selected(deletion: BranchDeletion, *, record: Callable[[DeleteResult], None] | None = None
                    ) -> tuple[DeleteResult, ...]:
    tips = {row.name: row.tip for row in deletion.page.rows}
    results: list[DeleteResult] = []
    for name in deletion.selected:
        result = DeleteResult(name, tips[name], origin_deletion.delete(
            deletion.page.repository, "origin", f"refs/heads/{name}", tips[name]))
        if record is not None:
            record(result)
        results.append(result)
    return tuple(results)


def origin_kept_branch(repository: Path, name: str) -> bool:
    """Check the push destinations after Git reports a failed deletion."""
    try:
        urls = git(repository, "remote", "get-url", "--push", "--all", "origin", timeout=30)
        ref = f"refs/heads/{name}"
        targets = urls.stdout.splitlines()
        if urls.returncode != 0 or not targets:
            return False
        for target in targets:
            heads = git(repository, "ls-remote", "--heads", "--", target, ref, timeout=30)
            if heads.returncode != 0 or not any(line.endswith(f"\t{ref}") for line in heads.stdout.splitlines()):
                return False
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def branch_delete_fact(repository: Path, deletion: DeleteResult) -> BranchDeleteFact:
    result = deletion.result
    fact: BranchDeleteFact = {"name": deletion.name, "tip": deletion.tip, "result": "unknown", "reason": ""}
    if isinstance(result, origin_deletion.Deleted):
        fact["result"] = "deleted"
    elif isinstance(result, origin_deletion.Absent):
        fact["result"] = "absent"
    elif result.cause is origin_deletion.RetentionCause.PROTECTION or origin_kept_branch(repository, deletion.name):
        fact.update(result="kept", reason=result.reason)
        if result.cause is origin_deletion.RetentionCause.GIT_FAILURE:
            fact["cause"] = branch_git_reason(result.reason, deletion.name)
    return fact


def branch_git_reason(reason: str, name: str) -> str:
    if "(stale info)" in reason:
        return "The branch moved before Git deleted it."
    if "(pre-receive hook declined)" in reason or "(hook declined)" in reason:
        stderr = reason.partition("\nstdout: ")[0].partition("; stderr: ")[2]
        remote_reasons = [line.removeprefix("remote: ").strip() for line in stderr.splitlines()
                          if line.startswith("remote: ") and not line.startswith("remote: error: hook declined to update ")]
        if remote_reasons:
            full_ref = r"refs/(?:heads|tags|remotes)/[^\s`'\"<>(),;]+"
            short_ref = rf"(?<![\w/.-]){re.escape(name)}(?![\w/-]|\.[\w/.-])"
            return re.sub(f"{full_ref}|{short_ref}", "[branch]", " ".join(remote_reasons))
        return "A Git hook refused the branch deletion."
    return "Git refused the branch deletion."


def branch_cause(fact: BranchDeleteFact) -> str:
    if "cause" in fact and fact["cause"] != "A Git hook refused the branch deletion.":
        return fact["cause"]
    reason = fact["reason"]
    return branch_git_reason(reason, fact["name"]) if reason.startswith("delete failed or branch moved;") else reason


def without_branches(page: BranchPage, names: set[str]) -> BranchPage:
    rows = tuple(row for row in page.rows if row.name not in names)
    removed_unowned = sum(isinstance(row, MergedUnownedBranch) and row.name in names for row in page.rows)
    return replace(page, rows=rows, unowned_total=page.unowned_total - removed_unowned)


def finish_deletion(deletion: BranchDeletion, *, receipt: change_page.NativePageWrite | None = None,
                    attempt: str = "") -> tuple[set[str], str]:
    page = deletion.page
    if receipt is None:
        results = delete_selected(deletion)
    else:
        results = delete_with_receipt(deletion, receipt, attempt)
    lines = [f"{result.name}: {' '.join(result.message.splitlines())}" for result in results]
    failures = [line for result, line in zip(results, lines) if not result.deleted]
    deleted = {result.name for result in results if result.deleted}
    if deleted:
        try:
            write_manifest(without_branches(page, deleted | deletion.kept_unowned))
        except OSError as error:
            print(f"review-links branch manifest: {error}", file=sys.stderr)
            failures.append("The original branch list could not be updated.")
    try:
        published = publish_for(page.repository, page.publisher)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, staff.StaffRefused, Refusal) as error:
        lines.append("Next page failed: " + " ".join(str(error).splitlines()))
        failures.append("The next branch page could not be prepared.")
    else:
        next_page = published.page
        try:
            atomic_file.write_text_atomic(page.folder / USED, next_page.folder.name + "\n", new_file_mode=0o600)
        except OSError as error:
            print(f"review-links branch marker: {error}", file=sys.stderr)
            failures.append("The next list could not be saved at this address.")
        if next_page.rows:
            shown = sum(isinstance(row, MergedUnownedBranch) for row in next_page.rows)
            lines.append(f"Next page: {published.url} ({shown} of {next_page.unowned_total} no-owner branches)")
        else:
            lines.append("No branches remain to delete.")
    try:
        change_page.send_to_staff(page.publisher, change_page.SENDER, "\n".join(lines))
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"review-links branch delivery: {error}", file=sys.stderr)
        failures.append("The branch results could not be sent.")
    return deleted, "\n".join(failures)


def delete_with_receipt(deletion: BranchDeletion, receipt: change_page.NativePageWrite,
                        attempt: str) -> tuple[DeleteResult, ...]:
    tips = {row.name: row.tip for row in deletion.page.rows}
    facts: dict[str, BranchDeleteFact] = {
        name: {"name": name, "tip": tips[name], "result": "unknown", "reason": ""}
        for name in deletion.selected}
    fields: dict[str, object] = {"branch_page": deletion.page.folder.name, "branch_attempt": attempt}
    path = deletion_evidence_path(receipt.receipts, receipt.key)

    def record(result: DeleteResult) -> None:
        facts[result.name] = branch_delete_fact(deletion.page.repository, result)
        fields["branch_results"] = list(facts.values())
        try:
            atomic_file.write_text_atomic(path, json.dumps(fields), new_file_mode=0o600)
        except OSError:
            print("review-links: Could not write the branch deletion evidence.", file=sys.stderr)

    results = delete_selected(deletion, record=record)
    fields["branch_results"] = list(facts.values())
    receipt.record(fields)
    return results


def publish(repository: Path) -> str:
    publisher = staff.snapshot().by_current_session(staff.caller_identity())
    if publisher is None:
        raise ValueError("the current session has no staff row")
    return publish_for(repository, publisher.id).url


def publish_for(repository: Path, publisher: staff.StaffId) -> PublishedBranchPage:
    listing = list_branches(repository, staff.snapshot(), history_roots())
    root = review_link.review_root()
    with build_folders.tool_folder("review-branches") as temporary:
        page = BranchPage(repository.resolve(), listing.rows, secrets.token_urlsafe(), publisher,
                          Path(temporary), listing.unowned_total)
        source = Path(temporary) / PAGE_NAME
        _ = source.write_bytes(render(page))
        url = review_link.snapshot_at(root, [source], new=True)[0]
    folder = root / urlsplit(url).path.split("/")[1]
    page = replace(page, folder=folder)
    write_manifest(page)
    return PublishedBranchPage(url, page)


def write_manifest(page: BranchPage) -> None:
    rows: list[object] = [asdict(row) for row in page.rows]
    for unavailable in page.unavailable:
        rows.insert(unavailable.position - 1, unavailable.saved)
    manifest = {"repository": str(page.repository), "rows": rows,
                "token": page.token, "unowned_total": page.unowned_total, "publisher": page.publisher}
    atomic_file.write_bytes_atomic(page.folder / MANIFEST, json.dumps(manifest).encode("utf-8"), mode=0o600)


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--list", action="store_true", help="print names and count without publishing a page")
    args = parser.parse_args(arguments)
    repository = Path.home() / ".claude"
    try:
        if cast(bool, args.list):
            listing = list_branches(repository, staff.snapshot(), history_roots())
            for row in listing.rows:
                print(row.name)
            print(f"{len(listing.rows)} branches")
        else:
            print(publish(repository))
    except (OSError, ValueError, subprocess.SubprocessError, staff.StaffRefused, Refusal) as error:
        print(f"branch_page: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
