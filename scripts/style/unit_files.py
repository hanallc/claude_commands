"""Find files held or changed by production unit worktrees."""

from __future__ import annotations

import sys
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from scripts.style.git_process import GitExitAnswers, parse_status_z, run_git

from scripts.style import style_ledger
from scripts.production import session_staff, staff, unit_lookup


@dataclass(frozen=True)
class UnitWorktree:
    staff_id: staff.StaffId
    unit: str
    branch: str
    worktree: Path
    merge_branch: str


@dataclass(frozen=True)
class UnitFilesWithoutBranches:
    staff_id: staff.StaffId
    unit: str
    worktree: Path


@dataclass(frozen=True)
class UnitTicketsOnly:
    staff_id: staff.StaffId
    unit: str


def git(repo: Path, *arguments: str) -> str:
    return run_git(("git", "-C", str(repo), *arguments)).stdout.decode().replace("\r\n", "\n").replace("\r", "\n")


def file_text(repo: Path, commit: str, path: str) -> str:
    """Read a Git blob, replacing non-UTF-8 bytes with U+FFFD."""
    return run_git(("git", "-C", str(repo), "cat-file", "blob", f"{commit}:{path}")).stdout.decode(errors="replace")


def unit_worktrees(doc: Path, *, resolver: session_staff.RowResolver | None = None) -> tuple[UnitWorktree, ...]:
    resolver = session_staff.RowResolver(staff.snapshot()) if resolver is None else resolver
    return tuple(row for row in _unit_file_sources(unit_lookup.doc_owner(doc, resolver.record), resolver)
                 if isinstance(row, UnitWorktree))


def _unit_file_sources(owner: staff.StaffRow, resolver: session_staff.RowResolver
                       ) -> tuple[UnitWorktree | UnitFilesWithoutBranches | UnitTicketsOnly, ...]:
    result: list[UnitWorktree | UnitFilesWithoutBranches | UnitTicketsOnly] = []
    for row in resolver.record.find(kind="unit", parent=owner.id):
        unit = row.name
        if isinstance(row.worktree, staff.RemovedWorktree):
            continue
        try:
            location = unit_lookup.local_worktree(session_staff.MemberFound(row))
        except staff.StaffUnreadable as error:
            _unit_problem(unit, str(error))
            result.append(UnitTicketsOnly(row.id, unit))
            continue
        if isinstance(location, staff.RemovedWorktree):
            continue
        branch = resolver.merge_branch(row)
        if isinstance(branch, session_staff.BranchUnreadable):
            _unit_problem(unit, branch.reason)
            result.append(UnitFilesWithoutBranches(row.id, unit, location.path))
            continue
        match resolver.unit_branch(row):
            case session_staff.Branch(name):
                result.append(UnitWorktree(row.id, unit, name, location.path, branch.name))
            case problem:
                _unit_problem(unit, problem.reason)
                result.append(UnitFilesWithoutBranches(row.id, unit, location.path))
    return tuple(result)


def _print_unit_problem(unit: str, reason: str) -> None:
    print(f"style: {unit}: {' '.join(reason.splitlines())}", file=sys.stderr)


_problem_reporter: ContextVar[Callable[[str, str], None]] = ContextVar("unit_problem_reporter", default=_print_unit_problem)


@contextmanager
def report_unit_problems_once() -> Generator[None]:
    """Report each unit problem once during one command."""
    reported: set[tuple[str, str]] = set()

    def report(unit: str, reason: str) -> None:
        problem = (unit, ' '.join(reason.splitlines()))
        if problem not in reported:
            reported.add(problem)
            _print_unit_problem(*problem)

    token = _problem_reporter.set(report)
    try:
        yield
    finally:
        _problem_reporter.reset(token)


def _unit_problem(unit: str, reason: str) -> None:
    _problem_reporter.get()(unit, reason)


def _branch_changes(repo: Path, branch: str, merge_branch: str) -> frozenset[str]:
    exists = run_git(("git", "-C", str(repo), "show-ref", "--verify", "--quiet",
                      "refs/heads/" + branch.removeprefix("refs/heads/")),
                     answers=GitExitAnswers(frozenset({0, 1})))
    if exists.returncode != 0:
        return frozenset()
    return frozenset(filter(None, git(repo, "diff", "--name-only", "--no-renames", "-z",
                                      f"{merge_branch}...{branch}").split("\0")))


def unit_file_holders(repo: Path, doc: Path, ledger: style_ledger.Ledger, own_unit: str = "") -> dict[str, frozenset[str]]:
    resolver = ledger.staff_resolver()
    record = resolver.record
    owner = unit_lookup.doc_owner(doc, record)
    parent = record.parent_of(owner)
    units = _unit_file_sources(owner, resolver)
    if parent is not None:
        units = (*_unit_file_sources(parent, resolver), *units)
    worktrees = dict.fromkeys(row.worktree for row in units if not isinstance(row, UnitTicketsOnly))
    branches = dict.fromkeys((row.branch, row.merge_branch) for row in units
                             if isinstance(row, UnitWorktree) and "HEAD" not in (row.branch, row.merge_branch))
    holders: dict[str, frozenset[str]] = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        dirty = {worktree: executor.submit(changed_files, worktree)
                 for worktree in worktrees if (worktree / ".git").exists()}
        committed = {pair: executor.submit(_branch_changes, repo, *pair) for pair in branches}
        for row in units:
            busy: set[str] = set()
            if isinstance(row, UnitWorktree) and "HEAD" in (row.branch, row.merge_branch):
                source = "unit" if row.branch == "HEAD" else "production"
                _unit_problem(row.unit, f"the {source} worktree has a detached HEAD")
            elif isinstance(row, UnitWorktree):
                busy.update(committed[row.branch, row.merge_branch].result())
            if not isinstance(row, UnitTicketsOnly) and row.worktree in dirty:
                busy.update(dirty[row.worktree].result())
            if str(row.staff_id) != own_unit:
                busy.update(ledger.open_ticket_files(str(row.staff_id)))
            holders[row.unit] = holders.get(row.unit, frozenset()) | frozenset(busy)
    return holders


def changed_files(repo: Path) -> frozenset[str]:
    return frozenset(parse_status_z(git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")))
