#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""File style decisions and track their answers and builds."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, redirect_stdout
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from enum import Enum
from functools import cached_property, partial
from pathlib import Path, PurePosixPath
from types import UnionType
from typing import TYPE_CHECKING, Literal, Protocol, cast, overload
from urllib.parse import quote

SCRIPTS = Path(__file__).resolve().parents[1]

from scripts.style import rules, style_config, style_reader
from scripts.style.style_reader import json_integer, json_list, json_object, json_text
from scripts.style import style_footprint
from scripts.style import style_ledger
from scripts.style import style_rules
from scripts.style.live_proposals import (DecisionQuery, ProposalFiles, ProposalReader, SavedApprovals, decision_files,
                                          live_proposals, proposal_store_issues, read_proposal, require_generated_body)
from scripts.style.approved_renames import (ApprovedRename, BindingRename, BindingScope, NoAppliedCheck, RenameNotApplied,
                              approved_rename, binding_rename, BindingScopeReader)
from scripts.style.declarations import Declaration, declaration_line
from scripts.production.issues import Issue, frontmatter, plain
from scripts.production import new_records, proposal_issue, record_store, session_staff, staff, unit_config, unit_lookup
from scripts.production.proposal_issue import (GOAL, INHERITED_FIELDS, STAR, ApprovedDecision, DecisionNotFiled, DeclinedDecision, Refusal,
                            UnansweredDecision, staff_reference, approve_unanswered, decision_answer, fill_ranking, refresh_decision)
from scripts.style.unit_files import file_text, git, unit_file_holders
from scripts.style.unit_plans import PilotCrates, PilotScope, crate_in_scope, family_pilot_scopes
from scripts.lib.process_failure import failure_detail
from scripts.lib.python_startup.sitecustomize import STARTUP_FILES
from scripts.lib.user_zone import user_zone

if TYPE_CHECKING:
    from scripts.style.add_style import NoStyleProduction, StandingStyleProduction


def _proposal_request(payload: object, *arguments: str) -> dict[str, object]:
    try:
        binary = style_reader.reader_binary(use="ticket" if arguments[0] == "ticket-work" else "reader")
        result = subprocess.run([str(binary), *arguments], input=json.dumps(payload),
                                text=True, capture_output=True, check=False)
        if result.returncode:
            raise style_reader.ReaderError(result.stderr.strip() or f"{arguments[0]} exited {result.returncode}")
        return json_object(cast(object, json.loads(result.stdout)))
    except (ValueError, OSError, style_reader.ReaderError) as error:
        raise style_ledger.LedgerError(f"cannot read proposal plan: {error}") from error


def proposal_command(*arguments: str) -> None:
    if len(arguments) == 2 and arguments[0] == "start" and staff.is_owner():
        path = Path(arguments[1]).expanduser()
        today = datetime.now(user_zone()).date()
        try:
            _ = proposal_issue.edit(path, {"stage": proposal_issue.IN_PROGRESS_STAGE}, today)
        except (ValueError, OSError, UnicodeError) as error:
            raise style_ledger.LedgerError(f"stderr: proposal_issue: {error}".rstrip()) from error
        return
    _ = _proposal_changed(*arguments)


def _proposal_changed(*arguments: str) -> bool:
    """Run proposal_issue.py, which writes on natedev. Return true when its answer names a change."""
    if not staff.is_owner():
        # The notes have the same place in both home folders.
        arguments = tuple(staff.owner_path(Path(word)) if word.startswith("/") else word for word in arguments)
    result = subprocess.run(
        [str(SCRIPTS / "lib/py"), str(SCRIPTS / "production/proposal_issue.py"), *arguments],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise style_ledger.LedgerError(failure_detail(result))
    return not result.stdout.rstrip().endswith(": unchanged")


def _ranking_inputs() -> str:
    """Stamp the issue membership, goals, export and ranking program."""
    from scripts.prioritize.renumber import GOALS_PATH, ISSUES_PATH, RANKINGS_FILENAME, VAULT_PATH

    try:
        if not stat.S_ISDIR(ISSUES_PATH.lstat().st_mode):
            return ""
        notes = (GOALS_PATH, *sorted(path for path in ISSUES_PATH.iterdir() if path.name.endswith(".md")))
        if any(not stat.S_ISREG(path.lstat().st_mode) or not os.access(path, os.R_OK) for path in notes):
            return ""
        paths = (*notes, VAULT_PATH / RANKINGS_FILENAME, SCRIPTS / "prioritize/renumber.py",
                 SCRIPTS / "prioritize/writer_lock.py",
                 *(SCRIPTS.parent / path for path in STARTUP_FILES), Path(sys.executable))
        stamps = tuple((str(path), record_store.file_stamp(path)) for path in paths)
    except OSError:
        return ""
    launcher = (os.environ.get("CLAUDE_PYTHON"), os.environ.get("PATH"), sys.version)
    return hashlib.sha256(repr((stamps, launcher)).encode()).hexdigest()


class RankingUnverified(Enum):
    INPUTS_UNVERIFIED = "inputs unverified"


@overload
def renumber(*, remember: Literal[False] = False) -> None: ...


@overload
def renumber(*, remember: Literal[True]) -> str | RankingUnverified: ...


def renumber(*, remember: bool = False) -> str | RankingUnverified | None:
    """Renumber the issues and return a stamp only for verified inputs."""
    command = [str(SCRIPTS / "lib/py"), str(SCRIPTS / "prioritize/renumber.py")]
    stamp = _ranking_inputs() if remember else ""
    current = subprocess.run([*command, "--check"], capture_output=True, text=True, check=False)
    if current.returncode:
        result = subprocess.run([*command, "--apply"], capture_output=True, text=True, check=False)
        if result.returncode:
            raise style_ledger.LedgerError(failure_detail(result))
        if remember:
            stamp = _ranking_inputs()
            if stamp:
                current = subprocess.run([*command, "--check"], capture_output=True, text=True, check=False)
    if not remember:
        return
    if stamp and current.returncode == 0 and stamp == _ranking_inputs():
        return stamp
    return RankingUnverified.INPUTS_UNVERIFIED


def is_decision(issue: Issue) -> bool:
    return (all(issue.value(key) for key in ("style_rule", "style_crate", "style_rule_blob"))
            and {"proposal", "style"} <= set(issue.fields.get("tags", [])))


def owned_decision_rules(unit: str) -> frozenset[str]:
    """Return the catalog rules that the unit's current family assignment owns."""
    row = staff_reference(unit, "unit")
    config = style_config.config_for_unit(row, staff.snapshot())
    families = config.assignment(row.name).families
    return frozenset(rule.rule_id for rule in rules.load_rules(config.route.checkout) if rule.family in families)


def approved_decisions(folder: Path, unit: str) -> tuple[Issue, ...]:
    owned_rules = owned_decision_rules(unit)
    members = staff.snapshot()
    parent = members.parent_of(staff_reference(unit, "unit"))
    owner = parent.id if parent is not None else None
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        issues = {str(issue.path): issue for issue in _open_store_issues(folder, "style", owner=owner) if is_decision(issue)}
        rows = [{"path": path, "name": item.path.name, "created": item.value("date_created"),
                 "rule": item.value("style_rule"), "approved": isinstance(decision_answer(item), ApprovedDecision)}
                for path, item in issues.items()]
        reply = _proposal_request({"operation": "decisions", "owned": sorted(owned_rules), "issues": rows}, "ticket-work")
        try:
            return tuple(issues[json_text(path)] for path in json_list(reply["paths"]))
        except (KeyError, style_reader.ReaderError) as error:
            raise style_ledger.LedgerError(f"invalid approved decisions: {error}") from error
    return tuple(sorted((issue for issue in _open_store_issues(folder, "style", owner=owner)
                         if is_decision(issue) and isinstance(decision_answer(issue), ApprovedDecision)
                         and issue.value("style_rule").removesuffix("#uncovered") in owned_rules),
                        key=lambda issue: (issue.value("date_created"), issue.path.name)))


def _open_store_issues(folder: Path, tag: str, *, owner: staff.StaffId | None = None) -> Iterator[Issue]:
    return (issue for issue in proposal_store_issues(folder, owner=owner)
            if issue.value("status") == "open" and tag in issue.fields.get("tags", []))


def ledger_path(issue: Path | Issue) -> Path:
    """Keep the original ledger key when a caller gives the List path."""
    if isinstance(issue, Issue):
        return _record_path(issue)
    return _record_path(read_proposal(issue)) if new_records.list_path(issue) else issue


def ledger_paths(issues: Iterable[Path]) -> tuple[Path, ...]:
    issues = tuple(issues)
    current = ProposalReader(issue for issue in issues if new_records.list_path(issue))
    return tuple(_record_path(current.read(issue)) if new_records.list_path(issue) else issue for issue in issues)


def _record_path(decision: Issue) -> Path:
    key = decision.value("record_key")
    return (Path(key.removeprefix("proposal/")) if new_records.list_path(decision.path) and key.startswith("proposal//")
            else decision.path)


def issue_findings(ledger: style_ledger.Ledger, issue: Path | Issue) -> tuple[style_ledger.HeldFinding, ...]:
    """The findings the issue shows: each finding filed to it, but not one a newer verdict withdrew."""
    return tuple(finding for finding in ledger.proposal_findings(ledger_path(issue))
                 if not isinstance(finding.state, style_ledger.Withdrawn))


def left_to_build(findings: tuple[style_ledger.HeldFinding, ...]) -> tuple[style_ledger.HeldFinding, ...]:
    """The findings that are not built or waived. issue_findings already leaves out the withdrawn ones."""
    return tuple(finding for finding in findings
                 if not isinstance(finding.state, (style_ledger.Built, style_ledger.Waived)))


def bare_duplicates(candidates: tuple[style_ledger.HeldFinding, ...],
                    holders: tuple[style_ledger.HeldFinding, ...]) -> dict[str, str]:
    """The qualified finding in holders that each bare duplicate in candidates duplicates, by finding id.

    A bare duplicate is a rename whose before has no `::` and whose before and after are the old and new name of a
    qualified rename in the same file under the same rule; the parent rule and its `#uncovered` part count as one.
    When several match, the nearest line wins, then the lower finding id. Only filed and built findings count: the
    ledger withdraws no other state, and a waived finding is not built.
    """
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        def sites(rows: tuple[style_ledger.HeldFinding, ...]) -> list[dict[str, object]]:
            return [{"id": row.finding_id, "path": row.path, "line": row.line, "rule": row.rule,
                     "before": row.before, "after": row.after, "state": style_ledger.held_state_name(row.state)}
                    for row in rows if row.kind == "rename"]

        reply = _proposal_request({"operation": "duplicates", "candidates": sites(candidates),
                                   "holders": sites(holders)}, "ticket-work")
        try:
            return {row.finding_id: json_text(reply[row.finding_id]) for row in candidates if row.finding_id in reply}
        except style_reader.ReaderError as error:
            raise style_ledger.LedgerError(f"invalid duplicate plan: {error}") from error
    pairs = [(finding, pair) for finding in holders if isinstance(finding.state, (style_ledger.Filed, style_ledger.Built))
             if isinstance(pair := approved_rename(finding.kind, finding.before, finding.after), ApprovedRename)]
    duplicates: dict[str, str] = {}
    for bare in candidates:
        if (bare.kind != "rename" or "::" in bare.before
                or not isinstance(bare.state, (style_ledger.Filed, style_ledger.Built))):
            continue
        matches = [finding for finding, pair in pairs
                   if (pair.old, pair.new, finding.path) == (bare.before, bare.after, bare.path)
                   and finding.rule.removesuffix("#uncovered") == bare.rule.removesuffix("#uncovered")]
        if matches:
            duplicates[bare.finding_id] = min(matches, key=lambda item: (abs(item.line - bare.line), item.finding_id)).finding_id
    return duplicates


def duplicate_line(duplicate: style_ledger.BareDuplicate) -> str:
    return f"drop {duplicate.finding_id} in {duplicate.decision}: duplicate of {duplicate.qualified}"


def workspace_directories(ledger: style_ledger.Ledger) -> tuple[str, ...]:
    from scripts.style import coverage_report

    return tuple(member.directory for member in coverage_report.workspace(ledger, ledger.synced_commit()))


def crate_for(directories: tuple[str, ...], path: str) -> str:
    # A finding names a site even when its coverage cell is the enclosing crate.
    return next((directory for directory in sorted(directories, key=len, reverse=True)
                 if path == directory or path.startswith(directory + "/")), ".")


@dataclass(frozen=True)
class IssueProject:
    short: str
    project: str


def issue_project(repo: Path, name: str, crate: str, vault: Path) -> IssueProject:
    manifest = repo / crate / "Cargo.toml"
    data = cast(dict[str, object], tomllib.loads(manifest.read_text()))
    package = cast(dict[str, object], data.get("package", {}))
    projects: dict[str, IssueProject] = {}
    for base in sorted((vault / "home-base").glob("issues - *.base")):
        match = re.search(r'project\.contains\(link\("([^"\n]+)"\)\)', base.read_text())
        if match:
            project = match.group(1)
            _ = projects.setdefault(project, IssueProject(base.stem.removeprefix("issues - "), project))
    package_name = package.get("name")
    if isinstance(package_name, str) and package_name in projects:
        return projects[package_name]
    if name in projects:
        return projects[name]
    print(f"no issue base for {name}: run /new_issue_base {name} in hanadocs")
    return IssueProject(name, name)


@dataclass(frozen=True, order=True)
class DecisionKey:
    rule: str
    crate: str
    # Decisions retain their historical text. A new blob gets a new decision and fresh rule-policy approval;
    # a human answer to the older text never silently approves the replacement.
    blob: str


def decision_key(finding: style_ledger.HeldFinding, directories: tuple[str, ...]) -> DecisionKey:
    return DecisionKey(finding.rule.removesuffix("#uncovered"), crate_for(directories, finding.path), finding.rule_blob)


UNSAFE_NAME = re.compile(r"[^\w .-]")
UNSAFE_CRATE_LABEL = re.compile(r"[^\w.+-]")
PLAIN_CRATE = re.compile(r"[A-Za-z0-9_./-]+")


def batch_name(key: DecisionKey) -> str:
    label = UNSAFE_NAME.sub("-", PurePosixPath(key.rule).stem).strip(" .-") or "rule"
    # The root crate has no crate part, so no crate path can give its name.
    if key.crate != ".":
        # A plain crate path shows each "/" as "+". A plain path holds no "+", so two plain paths give two labels.
        shown = key.crate.replace("/", "+")
        crate = UNSAFE_CRATE_LABEL.sub("-", shown).strip(".-")
        # Any other path can give the label of a plain path, so it adds a hash of the path.
        # A plain label cannot hold the parentheses, so no plain path gives a hashed name.
        plain_path = PLAIN_CRATE.fullmatch(key.crate) is not None and crate == shown
        label += f" {crate}" if plain_path else f" {crate} ({hashlib.sha256(key.crate.encode()).hexdigest()[:8]})"
    return f"style {label} {key.blob[:8]}.md"


DEFAULT_GOAL = "1 - Ship Hana"


@dataclass
class ProjectGoals:
    """Read the project goals once for a group of decision writes."""

    proposals: Path
    owner: staff.StaffId | None
    _goals: dict[str, str] = field(default_factory=dict, init=False)

    @cached_property
    def _counts(self) -> dict[str, Counter[str]]:
        counts: dict[str, Counter[str]] = defaultdict(Counter)
        for issue in proposal_store_issues(self.proposals, owner=self.owner):
            if issue.value("status") != "open" or "style" in issue.fields.get("tags", []):
                continue
            goal = plain(issue.value("backlog_goal"))
            if GOAL.fullmatch(goal):
                counts[plain(issue.value("project"))][goal] += 1
        return counts

    def goal(self, project: str) -> str:
        if project not in self._goals:
            counts = self._counts.get(plain(project))
            if counts:
                self._goals[project] = min(counts, key=lambda goal: (-counts[goal], int(goal.split(" - ", 1)[0]), goal))
            else:
                print(f"goal: no ranked {project} issue; default {DEFAULT_GOAL}")
                self._goals[project] = DEFAULT_GOAL
        return self._goals[project]


def project_goal(proposals: Path, project: str, *, owner: staff.StaffId | None = None) -> str:
    return ProjectGoals(proposals, owner).goal(project)


def proposed_ranking(kind: style_ledger.FindingKind, finding_count: int, goal: str) -> str:
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        reply = _proposal_request({"operation": "priority", "rename": kind == "rename", "count": finding_count,
                                   "goal": goal, "star": STAR}, "ticket-work")
        try:
            return json_text(reply.get("ranking"))
        except style_reader.ReaderError as error:
            raise style_ledger.LedgerError(f"invalid priority: {error}") from error
    effort = 1 if finding_count <= 3 else 2 if finding_count <= 15 else 3
    impact = 1 if kind == "rename" else 2
    return (f"goal {goal} · alignment {STAR * 2} · impact {STAR * impact} "
            + f"· urgency {STAR} · effort {STAR * effort}")


def proposal_kind(finding: style_ledger.HeldFinding, definition: rules.Rule) -> style_ledger.FindingKind:
    return "restructure" if definition.tier == "D" or definition.mode_propose else finding.kind


@dataclass(frozen=True)
class GitHubRuleRoot:
    repository: str
    branch: str

    def url(self, path: str) -> str:
        return f"https://github.com/{self.repository}/blob/{quote(self.branch, safe='')}/{quote(path, safe='/')}"


def github_rule_root(root: Path) -> GitHubRuleRoot:
    remote = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"],
                            capture_output=True, text=True, check=False)
    if remote.returncode:
        raise style_ledger.LedgerError(f"{root}: cannot read origin: {remote.stderr.strip()}")
    origin = remote.stdout.strip()
    match = re.fullmatch(r"(?:git@github\.com:|https://github\.com/)([^/\s]+/[^/\s]+)", origin)
    if match is None:
        raise style_ledger.LedgerError(f"{root}: non-GitHub origin {origin}")
    branch = subprocess.run(["git", "-C", str(root), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                            capture_output=True, text=True, check=False)
    name = branch.stdout.strip().removeprefix("origin/")
    if branch.returncode or not name:
        name = "main"
        print(f"rules: {root}: no origin/HEAD; default main")
    return GitHubRuleRoot(match[1].removesuffix(".git"), name)


@dataclass
class RuleLinker:
    repo: Path
    roots: dict[Path, GitHubRuleRoot] = field(default_factory=dict)

    def rule_url(self, rule: str) -> str:
        origin, separator, path = rule.removesuffix("#uncovered").partition(":")
        if not separator or origin not in {"global", "local"} or not path:
            raise style_ledger.LedgerError(f"invalid rule {rule}")
        if PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
            raise style_ledger.LedgerError(f"invalid rule path {rule}")
        root = (style_rules.NATE_STYLE_DIR if origin == "global" else self.repo).resolve()
        if root not in self.roots:
            self.roots[root] = github_rule_root(root)
        return self.roots[root].url(path)

    def urls(self, findings: tuple[style_ledger.HeldFinding, ...]) -> tuple[str, ...]:
        return tuple(sorted({self.rule_url(finding.rule) for finding in findings}))


def link_rules(ledger: style_ledger.Ledger, proposals: Path) -> None:
    owner = _configured_style_owner(ledger.repo)
    linker = RuleLinker(ledger.repo)
    linked = already = skipped = 0
    for issue in proposal_store_issues(proposals, owner=owner):
        path = issue.path
        if not is_decision(issue):
            continue
        if "style_rules" in issue.fields:
            already += 1
            continue
        findings = issue_findings(ledger, issue)
        if not findings:
            skipped += 1
            print(f"skipped {path}: no decision findings")
            continue
        proposal_command("rules", str(path), "--rules", ",".join(linker.urls(findings)))
        linked += 1
    print(f"linked {linked}, already linked {already}, skipped {skipped}")


def decision_kind(findings: tuple[style_ledger.HeldFinding, ...],
                  definitions: Mapping[str, rules.Rule]) -> style_ledger.FindingKind:
    kinds = {proposal_kind(item, definitions[item.rule.removesuffix("#uncovered")])
             if item.rule.removesuffix("#uncovered") in definitions else item.kind for item in findings}
    return "restructure" if "restructure" in kinds else "type" if "type" in kinds else "rename"


def family_units(doc: Path) -> dict[rules.Family, staff.StaffId]:
    record = staff.snapshot()
    resolver = session_staff.RowResolver(record)
    try:
        rows = unit_lookup.doc_units(doc, record)
    except staff.StaffUnreadable as error:
        raise style_ledger.LedgerError(str(error)) from error
    config = style_config.read_config(doc)
    units: dict[rules.Family, staff.StaffId] = {}
    for row in rows:
        if isinstance(row.worktree, staff.RemovedWorktree):
            continue
        match resolver.unit_config(row):
            case unit_config.UnitConfig(plan=unit_config.PlanFile()):
                for assignment in config.assignments:
                    if assignment.unit == row.name:
                        units.update((family, row.id) for family in assignment.families)
            case _:
                continue
    return units


@dataclass
class DecisionWriter:
    """What one command run loads once and shares for every decision it writes."""
    ledger: style_ledger.Ledger
    proposals: Path
    parent: str
    definitions: Mapping[str, rules.Rule]
    holders: Mapping[str, frozenset[str]]
    linker: RuleLinker
    repository: str
    standing: StandingStyleProduction | NoStyleProduction
    owner: staff.StaffId | None
    goals: ProjectGoals

    def text(self, key: DecisionKey, findings: tuple[style_ledger.HeldFinding, ...]) -> str:
        crate = key.crate if key.crate != "." else self.repository
        stem = PurePosixPath(key.rule).stem
        body = [f"# Style decision: {stem} in {crate}", "", f"Parent: {self.parent}", "",
                f"Kind: {decision_kind(findings, self.definitions)}", f"Rule: {key.rule}",
                f"Rule link: {self.linker.rule_url(key.rule)}",
                f"Findings: {len(findings)}; files: {len({finding.path for finding in findings})}", "",
                style_ledger.FINDING_REPLACEMENT_GUIDANCE, ""]
        seen: set[str] = set()
        for finding in sorted(findings, key=lambda item: (len(item.before) + len(item.after), item.path, item.line, item.finding_id)):
            if finding.path in seen:
                continue
            seen.add(finding.path)
            live = ", ".join(sorted(unit for unit, paths in self.holders.items() if finding.path in paths)) or "none"
            body.extend([f"## Example {len(seen)}", f"Site: {finding.path}:{finding.line}",
                         f"Live units holding file: {live}", "Before:", "```", finding.before, "```",
                         "After:", "```", finding.after, "```", ""])
            if len(seen) == 3:
                break
        body.append("Recommended answer: approve the described changes under this rule text.")
        return "\n".join(body) + "\n"

    def rule_approval(self, key: DecisionKey, inherited: Mapping[str, str]) -> dict[str, str]:
        """The approval fields of a rule that is always approved, as a user approval writes them, for a new decision
        that inherits no approval. Refuse when no live unit of the rule's family builds it."""
        definition = self.definitions.get(key.rule)
        if (definition is None or not isinstance(definition.approval, rules.AlwaysApproved)
                or isinstance(decision_answer(Issue(Path(), {name: [value] for name, value in inherited.items()})),
                              ApprovedDecision)):
            return {}
        from scripts.style.add_style import StandingStyleProduction

        units = family_units(self.standing.doc) if isinstance(self.standing, StandingStyleProduction) else {}
        unit = units.get(definition.approval.family)
        if unit is None:
            raise style_ledger.LedgerError(f"rule {key.rule} is always approved, but no {definition.approval.family} unit builds it")
        return {"unit": unit, "approved_by": f"rule {key.rule}",
                "approved_in": staff_reference(self.standing.name, "showrunner").id}

    def approve_by_rule(self, decision: Issue) -> None:
        """Approve an open decision still waiting for the user when its rule, whatever the blob, is always approved."""
        if not isinstance(decision_answer(decision), UnansweredDecision):
            return
        rule = decision.value("style_rule")
        approval = self.rule_approval(DecisionKey(rule, decision.value("style_crate"), decision.value("style_rule_blob")), {})
        if approval:
            # The answer is read again under the issue lock, so an approval written since the read above is kept.
            if (approve_unanswered(decision.path, {"unit": approval["unit"]},
                                   approval["approved_by"], approval["approved_in"], datetime.now(user_zone()).date())
                    if staff.is_owner() else
                    _proposal_changed("approve-unanswered", str(decision.path), "--unit", approval["unit"],
                                      "--by", approval["approved_by"], "--approved-in", approval["approved_in"])):
                    print(f"approved {decision.path}: rule {rule} is always approved")

    def create(self, key: DecisionKey, findings: tuple[style_ledger.HeldFinding, ...],
               inherited: Mapping[str, str]) -> Path:
        from scripts.lib import build_folders

        issue = self.proposals / batch_name(key)
        approval = self.rule_approval(key, inherited)
        project = issue_project(self.ledger.repo, self.repository, key.crate, self.proposals.parent)
        ranking = proposed_ranking(decision_kind(findings, self.definitions), len(findings),
                                   self.goals.goal(project.project))
        caller = staff.snapshot().by_current_session(staff.caller_identity())
        proposed_by = caller.id if caller is not None and caller.kind == "unit" else self.standing.name
        with build_folders.temporary_build_folder(build_folders.UniqueBuildFolder("style-decision-")) as scratch:
            body = scratch / "body.md"
            _ = body.write_text(self.text(key, findings))
            filed_path = scratch / "filed-path"
            files = (("--body-file", str(body), "--filed-path-file", str(filed_path)) if staff.is_owner()
                     # natedev cannot read or write a file of the Mac.
                     else (f"--body={body.read_text()}",))
            production = ("--production", self.owner) if self.owner is not None else ()
            proposal_command("create", str(issue), "--project", project.project, "--short", project.short,
                             "--proposed-by", proposed_by, *production, "--extra-tags", "style",
                             "--rule", key.rule, "--crate", key.crate, "--rule-blob", key.blob,
                             "--count", str(len(findings)), *files,
                             "--proposed-ranking", ranking, "--initial-fields", json.dumps({**inherited, **approval}),
                             "--rules", ",".join(self.linker.urls(findings)),
                             "--report-after-style-update")
            if not staff.is_owner():
                raise style_ledger.LedgerError(f"{issue.name}: {staff.OWNER_MACHINE} has the new decision. "
                                               + "Run this command again when the note is on the Mac.")
            issue = Path(filed_path.read_text(encoding="utf-8"))
        if approval:
            print(f"approved {issue}: rule {key.rule} is always approved")
        return issue

    def refresh(self, decision: Issue) -> None:
        """Write the decision's count, examples and open ranking only when its bytes change."""
        key = DecisionKey(decision.value("style_rule"), decision.value("style_crate"), decision.value("style_rule_blob"))
        findings = issue_findings(self.ledger, decision)
        ranking = proposed_ranking(decision_kind(findings, self.definitions), len(findings),
                                   self.goals.goal(plain(decision.value("project"))))
        if staff.is_owner():
            _ = refresh_decision(decision.path, len(findings), self.text(key, findings), ranking,
                                 datetime.now(user_zone()).date())
        else:
            proposal_command("refresh", str(decision.path), "--count", str(len(findings)),
                             f"--body={self.text(key, findings)}", f"--proposed-ranking={ranking}")


def _style_owner(standing: StandingStyleProduction | NoStyleProduction) -> staff.StaffId | None:
    try:
        return staff_reference(standing.name, "showrunner").id
    except Refusal:
        from scripts.style.add_style import StandingStyleProduction

        if isinstance(standing, StandingStyleProduction):
            raise
        return None


def _configured_style_owner(repo: Path) -> staff.StaffId | None:
    from scripts.style.add_style import configured_style_production

    return _style_owner(configured_style_production(repo))


def decision_writer(ledger: style_ledger.Ledger, proposals: Path, parent: str) -> DecisionWriter:
    from scripts.style.add_style import StandingStyleProduction, configured_style_production

    standing = configured_style_production(ledger.repo)
    holders = unit_file_holders(ledger.repo, standing.doc, ledger) if isinstance(standing, StandingStyleProduction) else {}
    owner = _style_owner(standing)
    return DecisionWriter(ledger, proposals, parent, {rule.rule_id: rule for rule in rules.load_rules(ledger.repo)},
                          holders, RuleLinker(ledger.repo), ledger.git_common_directory(ledger.repo).parent.name, standing,
                          owner, ProjectGoals(proposals, owner))


def find_decision(proposals: Path, key: DecisionKey, *, owner: staff.StaffId | None = None) -> Path | DecisionNotFiled:
    return find_decisions(proposals, (key,), owner=owner)[key]


def find_decisions(proposals: Path, keys: Iterable[DecisionKey], *,
                   owner: staff.StaffId | None) -> dict[DecisionKey, Path | DecisionNotFiled]:
    keys = tuple(dict.fromkeys(keys))
    return dict(zip(keys, decision_files((DecisionQuery(str(proposals / batch_name(key)), key.rule, key.crate, key.blob)
                                          for key in keys), owner=owner), strict=True))


# The close reasons that complete and the withdrawal write. A closed decision with no answer takes a later
# finding only under one of them.
BUILT_REASON = "built in "
NOTHING_LEFT_REASON = "nothing left to build: "
FINISHED_REASONS = (BUILT_REASON, NOTHING_LEFT_REASON)


@dataclass(frozen=True)
class RankWait:
    """The family's work at the file waits: a family ranked above it has open work there."""
    family: rules.Family
    path: str
    higher: rules.Family

    def line(self) -> str:
        return f"waiting {self.family}: {self.path} has open {self.higher} work"


def ranked_below_unit(family: rules.Family, crate: str, scopes: Mapping[rules.Family, PilotScope]) -> bool:
    """Whether a family ranked above family has a unit whose pilot scope holds crate."""
    return any(higher in scopes and crate_in_scope(scopes[higher], crate) for higher in rules.ranked_above(family))


@dataclass(frozen=True)
class RankedWork:
    """The families with open work at each file."""
    families: Mapping[str, frozenset[rules.Family]]

    _planned: Mapping[rules.Family, dict[str, RankWait]] = field(default_factory=dict[rules.Family, dict[str, RankWait]], compare=False)

    def waits(self, family: rules.Family) -> dict[str, RankWait]:
        """Each file where family waits, with the highest family ranked above it that has open work there."""
        if family in self._planned:
            return self._planned[family].copy()
        above = rules.ranked_above(family)
        return {path: RankWait(family, path, next(higher for higher in above if higher in present))
                for path, present in self.families.items() if not present.isdisjoint(above)}


# A cell in one of these states has work that has not landed in the synced tip.
OPEN_CELL_STATES: frozenset[style_ledger.CellState] = frozenset({"open", "stale", "awaiting merge"})


class RankExemptions:
    """Decision B's finding-level exceptions, located in the synced file, shared by one planning or filing run."""

    def __init__(self, ledger: style_ledger.Ledger, tip: str) -> None:
        self.ledger: style_ledger.Ledger = ledger
        self.tip: str = tip
        self.sources: dict[str, str] = {}
        self.binding_scopes: dict[str, BindingScopeReader] = {}
        self.test_ranges: dict[str, tuple[tuple[int, int], ...]] = {}
        self.types: dict[str, list[style_ledger.HeldFinding]] = {}
        self.types_loaded: bool = False

    def source(self, path: str) -> str:
        if path not in self.sources:
            try:
                blob = GitProposalReader(self.ledger).blob(self.tip, path)
                self.sources[path] = git(self.ledger.repo, "show", blob) if blob else ""
            except style_ledger.GitReadFailed:
                raise
            except style_ledger.LedgerError:
                self.sources[path] = ""
        return self.sources[path]

    def located_line(self, finding: style_ledger.HeldFinding) -> int:
        lines = self.source(finding.path).splitlines()
        matches = [line for line, text in enumerate(lines, 1) if text.strip() == finding.text.strip()]
        if not matches:
            return 0
        distance = min(abs(line - finding.line) for line in matches)
        nearest = [line for line in matches if abs(line - finding.line) == distance]
        return nearest[0] if len(nearest) == 1 else 0

    def allows(self, finding: style_ledger.HeldFinding, family: rules.Family) -> bool:
        if family == "names":
            rename = binding_rename(finding.kind, finding.before, finding.after, finding.line, finding.text)
            if not isinstance(rename, BindingRename):
                return False
            if finding.path not in self.binding_scopes:
                self.binding_scopes[finding.path] = BindingScopeReader(self.source(finding.path))
            return isinstance(self.binding_scopes[finding.path].scope(rename), BindingScope)
        if family != "values" or PurePosixPath(finding.rule.partition(":")[2]).stem != "no-magic-values":
            return False
        if finding.path not in self.test_ranges:
            source = self.source(finding.path)
            tokenized = style_footprint.tokenized_text(source)
            path = PurePosixPath(finding.path)
            self.test_ranges[finding.path] = (
                ((1, len(source.splitlines())),) if "tests" in path.parts or path.name == "tests.rs" else
                tuple((tokenized.lines[start], tokenized.lines[end - 1])
                      for start, end in style_footprint.cfg_test_items(tuple(t.value for t in tokenized.tokens))))
        line = self.located_line(finding)
        modules = [(start, end) for start, end in self.test_ranges[finding.path] if start <= line <= end]
        if not modules:
            return False
        if not self.types_loaded:
            definitions = {rule.rule_id: rule for rule in rules.load_rules(self.ledger.repo)}
            for held in self.ledger.held_findings(style_ledger.AllHeldFindings()):
                definition = definitions.get(held.rule.removesuffix("#uncovered"))
                if (definition is not None and definition.family == "types"
                        and isinstance(held.state, style_ledger.Unfiled | style_ledger.Filed)):
                    self.types.setdefault(held.path, []).append(held)
            self.types_loaded = True
        # An unlocated types site cannot establish that the module is free of types work.
        occupied = [self.located_line(held) for held in self.types.get(finding.path, ())]
        return 0 not in occupied and any(not any(start <= other <= end for other in occupied) for start, end in modules)


class ProposalGitReader(Protocol):
    """The git inputs shared by refill and the split scan."""

    def blob(self, commit: str, path: str) -> str: ...

    def crate_directories(self, commit: str) -> tuple[str, ...]: ...


class GitProposalReader:
    """Read proposal inputs with refill's existing git commands."""

    def __init__(self, ledger: style_ledger.Ledger) -> None:
        self.ledger: style_ledger.Ledger = ledger

    def blob(self, commit: str, path: str) -> str:
        try:
            # A successful tree read distinguishes an absent file from a failed Git read.
            listing = git(self.ledger.repo, "ls-tree", "-z", "--full-tree", commit, "--", path)
            for entry in filter(None, listing.split("\0")):
                metadata, name = entry.split("\t", 1)
                _mode, kind, blob = metadata.split()
                if name == path and kind == "blob":
                    return blob
            return ""
        except style_ledger.GitReadFailed:
            raise
        except style_ledger.LedgerError:
            return ""

    def crate_directories(self, commit: str) -> tuple[str, ...]:
        from scripts.style import coverage_report

        return tuple(member.directory for member in coverage_report.workspace(self.ledger, commit))


@dataclass(frozen=True)
class DefaultProposalReads:
    """Use refill's existing git commands."""


_DEFAULT_PROPOSAL_READS = DefaultProposalReads()


def judged_at_current_file(ledger: style_ledger.Ledger, finding: style_ledger.HeldFinding, tip: str) -> bool:
    """Whether the shared evidence permits filing, including existing untracked findings."""
    return isinstance(ledger.finding_site(finding, tip),
                      (style_ledger.UnchangedSite, style_ledger.FilingEligibleWithoutHistory))


def print_finding_waits(issue: Path, waits: Mapping[tuple[str, str], int]) -> None:
    """One waiting line per file and unchanged reason, with the affected finding count."""
    for (path, reason), count in sorted(waits.items()):
        noun = "finding" if count == 1 else "findings"
        print(f"waiting {issue}: {path} {reason} ({count} {noun})")


def _rank_family(value: object) -> rules.Family:
    if isinstance(value, str) and value in (*rules.FAMILY_RANKS, "modules"):
        return value
    raise style_ledger.LedgerError(f"unknown family in the ranking plan: {value!r}")


def _rust_ranked_work(ledger: style_ledger.Ledger, cells: Iterable[style_ledger.Cell],
                      scopes: Mapping[rules.Family, PilotScope]) -> RankedWork:
    request: dict[str, object] = {"operation": "ranking", "repo": str(ledger.repo), "ledger": str(ledger.database),
               "ranked": rules.FAMILY_RANKS,
               "cells": [asdict(cell) for cell in cells],
               "scopes": {family: ({"kind": "crates", "crates": sorted(scope.members)} if isinstance(scope, PilotCrates)
                                   else {"kind": "all_crates"}) for family, scope in scopes.items()}}
    reply = _proposal_request(request, "ticket-work")
    try:
        families: dict[str, frozenset[rules.Family]] = {
            path: frozenset(_rank_family(value) for value in json_list(values))
            for path, values in json_object(reply["families"]).items()
        }
        waits = json_object(reply["waits"])
        return RankedWork(families, {family: {path: RankWait(family, path, _rank_family(higher))
                                            for path, higher in json_object(waits[family]).items()}
                                     for family in rules.FAMILY_RANKS})
    except (KeyError, style_reader.ReaderError) as error:
        raise style_ledger.LedgerError(f"invalid proposal ranking: {error}") from error


def ranked_work(ledger: style_ledger.Ledger, cells: Iterable[style_ledger.Cell],
                scopes: Mapping[rules.Family, PilotScope], *,
                reader: ProposalGitReader | DefaultProposalReads = _DEFAULT_PROPOSAL_READS) -> RankedWork:
    """The open work of each family that has a unit, in that unit's pilot scope.

    Open work at a file is a cell in OPEN_CELL_STATES, a filed finding (its decision unanswered or approved and not
    built), or an unfiled finding judged at the file the synced tip has. A finding takes its family from its own rule
    in the catalog, so it counts also when its rule has no cell.
    """

    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        return _rust_ranked_work(ledger, cells, scopes)

    def counts(family: rules.Family, crate: str) -> bool:
        return family in scopes and crate_in_scope(scopes[family], crate)

    work: dict[str, set[rules.Family]] = defaultdict(set)
    for cell in cells:
        if cell.family is not None and cell.state in OPEN_CELL_STATES and counts(cell.family, cell.crate):
            work[cell.path].add(cell.family)
    families: dict[str, rules.Family | None] = {rule.rule_id: rule.family for rule in rules.load_rules(ledger.repo)}
    findings = tuple(finding for finding in ledger.held_findings(style_ledger.AllHeldFindings())
                     if isinstance(finding.state, style_ledger.Filed | style_ledger.Unfiled)
                     and families.get(finding.rule.removesuffix("#uncovered")) in scopes)
    if findings:
        if isinstance(reader, DefaultProposalReads):
            reader = GitProposalReader(ledger)
        tip = ledger.synced_commit()
        directories = reader.crate_directories(tip)
        eligible = tuple(finding for finding in findings
                         if (family := families.get(finding.rule.removesuffix("#uncovered"))) is not None
                         and counts(family, crate_for(directories, finding.path)))
        evidence = ledger.finding_sites((finding for finding in eligible if isinstance(finding.state, style_ledger.Unfiled)), tip)
        for finding in eligible:
            family = families.get(finding.rule.removesuffix("#uncovered"))
            if family is not None and counts(family, crate_for(directories, finding.path)) and (
                    isinstance(finding.state, style_ledger.Filed)
                    or isinstance(evidence[finding.finding_id],
                                  (style_ledger.UnchangedSite, style_ledger.FilingEligibleWithoutHistory))):
                work[finding.path].add(family)
    return RankedWork({path: frozenset(present) for path, present in work.items()})


@dataclass(frozen=True)
class FilingResult:
    filed: tuple[Path, ...]
    skipped: tuple[Path, ...]


@dataclass
class FilingTimes:
    started: float
    part: str | None = "open"
    part_started: float = field(init=False)
    seconds: dict[str, float] = field(default_factory=dict[str, float])
    findings: int = 0
    decisions: int = 0

    def __post_init__(self) -> None:
        self.part_started = self.started

    def start_part(self, part: str | None) -> None:
        now = time.monotonic()
        if self.part is not None:
            self.seconds[self.part] = now - self.part_started
        self.part = part
        self.part_started = now

    def line(self) -> str:
        self.start_part(None)
        seconds = self.seconds
        return (f"style_proposals: file times open {seconds.get('open', 0):.1f} s, "
                f"follow {seconds.get('follow', 0):.1f} s, withdrawal {seconds.get('withdrawal', 0):.1f} s, "
                f"read {seconds.get('read', 0):.1f} s, write {seconds.get('write', 0):.1f} s "
                f"({self.findings} findings in {self.decisions} decisions), "
                f"refresh {seconds.get('refresh', 0):.1f} s, total {self.part_started - self.started:.1f} s")


@dataclass(frozen=True)
class WaiveWithAnswer:
    """The user declined the decision. Its words waive each finding that joins it."""
    words: str


@dataclass(frozen=True)
class ReopenBuiltDecision:
    """The decision is closed and nothing is left to build in it: each finding is built, waived or withdrawn.

    A finding that joins it opens it again with its answer.
    """


@dataclass(frozen=True)
class JoinOpenDecision:
    """The decision is open. A finding joins it with no change to its answer."""


JoinAction = WaiveWithAnswer | ReopenBuiltDecision | JoinOpenDecision


def join_action(ledger: style_ledger.Ledger, decision: Issue) -> JoinAction:
    """What the decision's answer does to findings that join it.

    Refuse a closed decision with a filed finding, or one with no answer that a person closed.
    """
    issue, fields = decision
    answer = decision_answer(decision)
    if isinstance(answer, DeclinedDecision):
        return WaiveWithAnswer(answer.words)
    closed = fields.get("status") == ["closed"]
    if closed:
        if not isinstance(answer, ApprovedDecision) and not fields.get("reason", [""])[0].startswith(FINISHED_REASONS):
            raise style_ledger.LedgerError(f"{issue}: closed decision has no approval")
        if left_to_build(issue_findings(ledger, decision)):
            raise style_ledger.LedgerError(f"{issue}: closed decision has unbuilt findings")
    try:
        require_generated_body(decision)
    except Refusal as error:
        raise style_ledger.LedgerError(str(error)) from error
    return ReopenBuiltDecision() if closed else JoinOpenDecision()


def apply_answer(ledger: style_ledger.Ledger, issue: Path, action: JoinAction, finding_ids: tuple[str, ...]) -> None:
    """Waive the joining findings of a declined decision, or reopen a built one.

    The answer acts only on pending findings, so with none it does nothing.
    """
    if not finding_ids:
        return
    if isinstance(action, WaiveWithAnswer):
        _ = ledger.decline_findings(finding_ids, action.words, style_ledger.WaiveByPerson("user"))
    elif isinstance(action, ReopenBuiltDecision):
        proposal_command("reopen", str(issue))


@dataclass(frozen=True)
class DecisionFiling:
    issue: Path
    action: JoinAction


def confirm_list_report(issue: Path, folder: Path, *, owner: staff.StaffId | None) -> None:
    """Confirm the List report before any finding changes its state or destination."""
    if not staff.is_owner():
        proposal_command("list-report", str(issue), "--folder", staff.owner_path(folder),
                         *(("--production", owner) if owner is not None else ()))
        return
    try:
        proposal_issue.ensure_decision_list_report(issue, folder, owner=owner)
    except (ValueError, OSError, UnicodeError) as error:
        raise style_ledger.LedgerError(str(error)) from error


def file_decision(writer: DecisionWriter, key: DecisionKey, items: tuple[style_ledger.HeldFinding, ...]) -> DecisionFiling:
    """File the findings or waive them when their decision is declined."""
    existing = find_decision(writer.proposals, key, owner=writer.owner)
    issue = writer.create(key, items, {}) if isinstance(existing, DecisionNotFiled) else existing
    decision = read_proposal(issue)
    action = join_action(writer.ledger, decision)
    finding_ids = tuple(finding.finding_id for finding in items)
    if isinstance(action, ReopenBuiltDecision):
        apply_answer(writer.ledger, issue, action, finding_ids)
    elif isinstance(action, JoinOpenDecision) and isinstance(existing, Path):
        writer.approve_by_rule(decision)
    confirm_list_report(issue, writer.proposals, owner=writer.owner)
    if isinstance(action, WaiveWithAnswer):
        apply_answer(writer.ledger, issue, action, finding_ids)
    else:
        path = _record_path(decision)
        for finding in items:
            writer.ledger.file_held(finding.finding_id, path)
    return DecisionFiling(issue, action)


def file_proposals(ledger: style_ledger.Ledger, proposals: Path, parent: str, *, times: FilingTimes | None = None) -> FilingResult:
    if times is None:
        times = FilingTimes(time.monotonic(), part=None)
    with ledger.on_demand_tip_facts(limit_trees=True):
        return _file_proposals(ledger, proposals, parent, times)


def _filing_keys(findings: tuple[style_ledger.HeldFinding, ...], waiting: set[str],
                 definitions: Mapping[str, rules.Rule], directories: tuple[str, ...]) -> dict[str, DecisionKey]:
    keys: dict[str, DecisionKey] = {}
    if style_config.ticket_source() is style_config.ReaderSource.PYTHON:
        for finding in findings:
            if finding.finding_id in waiting:
                continue
            if style_ledger.rule_changed_since_judged(finding, definitions):
                print(f"skipped {finding.finding_id}: rule changed since judged")
            else:
                keys[finding.finding_id] = decision_key(finding, directories)
        return keys
    pins: dict[str, set[str]] = {}
    for finding in findings:
        if finding.finding_id not in waiting:
            pins.setdefault(style_ledger.base_rule(finding.rule), set()).add(finding.rule_blob)
    identities = {key: rules.historical_identities(blobs, definitions[key])
                  for key, blobs in pins.items() if key in definitions}
    rows: list[dict[str, str]] = []
    for finding in findings:
        definition = definitions.get(style_ledger.base_rule(finding.rule))
        rows.append({"id": finding.finding_id, "path": finding.path, "rule": finding.rule,
                     "blob": finding.rule_blob, "current_identity": definition.judgment_identity if definition else "",
                     "judged_identity": identities[style_ledger.base_rule(finding.rule)][finding.rule_blob]
                     if definition and finding.finding_id not in waiting else ""})
    plan = _proposal_request({"operation": "filing", "directories": directories,
                              "waiting": sorted(waiting), "findings": rows}, "ticket-work")
    if plan.keys() != {finding.finding_id for finding in findings}:
        raise style_ledger.LedgerError("filing plan differs from the requested findings")
    for finding in findings:
        identity = finding.finding_id
        try:
            choice = json_object(plan[identity])
            match choice["status"]:
                case "open_ticket" if identity in waiting:
                    continue
                case "changed_rule":
                    print(f"skipped {identity}: rule changed since judged")
                case "batch" if identity not in waiting:
                    keys[identity] = DecisionKey(json_text(choice["rule"]), json_text(choice["member"]), json_text(choice["blob"]))
                case _:
                    raise style_ledger.LedgerError(f"{identity}: invalid filing plan")
        except (KeyError, style_reader.ReaderError) as error:
            raise style_ledger.LedgerError(f"{identity}: incomplete filing plan: {error}") from error
    return keys


def _file_proposals(ledger: style_ledger.Ledger, proposals: Path, parent: str, times: FilingTimes) -> FilingResult:
    from scripts.style.add_style import StandingStyleProduction

    writer = decision_writer(ledger, proposals, parent)
    # Filing never puts a site whose declaration moved or is gone in a decision. Its left lines wait for a person.
    times.start_part("follow")
    follow = run_follow(writer, unfiled_and_filed(ledger), dry_run=False)
    times.start_part(None)
    print(follow_totals(follow))
    times.start_part("withdrawal")
    follow_skipped = follow.skipped
    del follow
    skipped = [*follow_skipped, *run_withdrawal(writer, dry_run=False)]
    times.start_part("read")
    directories = workspace_directories(ledger)
    waiting = ledger.held_findings(style_ledger.UnfiledFindingsFromOpenTickets())
    for ticket, count in sorted(Counter(finding.ticket for finding in waiting).items()):
        print(f"held for open ticket {ticket}: {count} findings")
    waiting_ids = {finding.finding_id for finding in waiting}
    batches: dict[DecisionKey, list[style_ledger.HeldFinding]] = defaultdict(list)
    unfiled = ledger.held_findings(style_ledger.HeldFindingsInState("unfiled"))
    keys = _filing_keys(unfiled, waiting_ids, writer.definitions, directories)
    candidates: list[tuple[style_ledger.HeldFinding, rules.Family | None]] = [
        (finding, writer.definitions[key.rule].family) for finding in unfiled
        if (key := keys.get(finding.finding_id)) is not None
    ]
    # The units and cells are read only when a finding of a family ranked below another can wait.
    scopes: Mapping[rules.Family, PilotScope] = {}
    work = RankedWork({})
    if isinstance(writer.standing, StandingStyleProduction) and any(
            family is not None and rules.ranked_above(family) for _, family in candidates):
        owners = family_units(writer.standing.doc)
        if owners:
            scopes = {family: scope for family, scope in family_pilot_scopes(writer.standing.doc, ledger.repo).items()
                      if family in owners}
            work = ranked_work(ledger, ledger.cells(), scopes)
    family_waits = {family: work.waits(family) for family in rules.FAMILY_RANKS}
    tip = ledger.synced_commit()
    exemptions = RankExemptions(ledger, tip)
    waits: set[str] = set()
    for finding, family in candidates:
        if family is not None and ranked_below_unit(family, crate_for(directories, finding.path), scopes):
            wait = family_waits[family].get(finding.path)
            if wait is not None and not exemptions.allows(finding, family):
                waits.add(wait.line())
                continue
            # A lower-rank finding judged at an older file waits for the judgment that reads the file again.
            if not judged_at_current_file(ledger, finding, tip):
                print(f"waiting {finding.finding_id}: {finding.path} changed since it was judged")
                continue
        batches[keys[finding.finding_id]].append(finding)
    for line in sorted(waits):
        print(line)
    written: list[Path] = []
    times.start_part("write")
    for key, items in sorted(batches.items()):
        issue = proposals / batch_name(key)
        try:
            filed = file_decision(writer, key, tuple(items))
            issue, action = filed.issue, filed.action
            if isinstance(action, WaiveWithAnswer):
                print(f"waived {len(items)} findings in {issue}: declined: {action.words}")
            else:
                written.append(issue)
                times.decisions += 1
                times.findings += len(items)
                print(f"filed {issue}")
        except (style_ledger.LedgerError, Refusal) as error:
            skipped.append(issue)
            print(skip_line(issue, error))
    # Also finish a refresh interrupted after all ledger moves reached disk.
    # Only an open decision can get new findings, so a closed one needs no repair.
    # An open decision filed before its rule was always approved leaves the user's list here, whatever its blob.
    times.start_part("refresh")
    for decision in _open_store_issues(proposals, "style", owner=writer.owner):
        if decision.path not in skipped and is_decision(decision):
            try:
                # Only a decision whose findings this ledger holds is this production's own.
                if issue_findings(ledger, decision):
                    writer.approve_by_rule(decision)
                    writer.refresh(decision)
            except (style_ledger.LedgerError, Refusal) as error:
                skipped.append(decision.path)
                print(skip_line(decision.path, error))
    times.start_part(None)
    return FilingResult(tuple(written), tuple(skipped))


def skip_line(issue: Path, error: ValueError) -> str:
    return f"skipped {issue}: {str(error).removeprefix(f'{issue}: ')}"


def rank_proposals(ledger: style_ledger.Ledger, proposals: Path) -> None:
    owner = _configured_style_owner(ledger.repo)
    definitions = {rule.rule_id: rule for rule in rules.load_rules(ledger.repo)}
    directories = workspace_directories(ledger)
    goals = ProjectGoals(proposals, owner)
    ranked = 0
    for issue in _open_store_issues(proposals, "style", owner=owner):
        if not is_decision(issue):
            continue
        try:
            findings = issue_findings(ledger, issue)
            if not findings:
                raise style_ledger.LedgerError("no decision findings")
            unknown = sorted({finding.rule.removesuffix("#uncovered") for finding in findings} - set(definitions))
            if unknown:
                raise style_ledger.LedgerError(f"unknown rule {unknown[0]}")
            if len({crate_for(directories, finding.path) for finding in findings}) != 1:
                raise style_ledger.LedgerError("findings do not form one proposal batch")
            ranking = proposed_ranking(decision_kind(findings, definitions), len(findings),
                                       goals.goal(plain(issue.value("project"))))
            if (fill_ranking(issue.path, ranking) if staff.is_owner() else
                    _proposal_changed("fill-ranking", str(issue.path), f"--proposed-ranking={ranking}")):
                ranked += 1
                print(f"ranked {issue.path}")
        except (style_ledger.LedgerError, Refusal, OSError, UnicodeError) as error:
            print(f"skipped {issue.path}: {error}")
    print(f"ranked {ranked} issues")


def files_at(repo: Path, tip: str, paths: tuple[str, ...]) -> frozenset[str]:
    """The paths that are files at the tip."""
    if not paths:
        return frozenset()
    return frozenset(path for path in git(repo, "ls-tree", "-r", "-z", "--name-only", tip, "--", *paths).split("\0") if path)


class MovedSites:
    """Where filed findings' sites went between the commit each was judged at and the synced tip, read once per refill."""

    def __init__(self, ledger: style_ledger.Ledger, tip: str) -> None:
        self.ledger: style_ledger.Ledger = ledger
        self.tip: str = tip
        self.changed: dict[str, tuple[str, ...]] = {}
        self.lines: dict[tuple[str, str], frozenset[str]] = {}

    def destinations(self, findings: tuple[style_ledger.HeldFinding, ...]) -> dict[str, str]:
        """The file at tip that each moved finding's site went to, by finding id.

        A site moved when no line of its file at tip contains the finding's one-line text, stripped, and it moved into
        exactly one file that gained the line since the finding was judged: changed since that commit, without the line
        there and with it at tip. A finding with no judged commit, or whose text is still in its file, or went to no
        file or to several, is left out.
        """
        if findings and style_config.ticket_source() is style_config.ReaderSource.RUST:
            ids = [finding.finding_id for finding in findings]
            reply = _proposal_request({"operation": "destinations", "repo": str(self.ledger.repo),
                                       "ledger": str(self.ledger.database), "tip": self.tip, "ids": ids}, "ticket-work")
            try:
                moves = json_object(reply.get("moved"))
                if not moves.keys() <= set(ids):
                    raise style_ledger.LedgerError("destination plan includes unknown findings")
                return {identity: json_text(path) for identity, path in moves.items()}
            except style_reader.ReaderError as error:
                raise style_ledger.LedgerError(f"invalid destination plan: {error}") from error
        moved: dict[str, str] = {}
        for finding in findings:
            text = finding.text.strip()
            if len(text.splitlines()) != 1 or any(text in line for line in self.lines_at(self.tip, finding.path)):
                continue
            anchor = self.ledger.finding_anchor(finding)
            if isinstance(anchor, style_ledger.NeedsJudgment):
                continue
            gained = [path for path in self.changed_since(anchor.commit)
                      if path != finding.path and text in self.lines_at(self.tip, path)
                      and text not in self.lines_at(anchor.commit, path)]
            if len(gained) == 1:
                moved[finding.finding_id] = gained[0]
        return moved

    def changed_since(self, commit: str) -> tuple[str, ...]:
        """The files at tip that changed since commit, also the ones added."""
        if commit not in self.changed:
            # `-z --name-status` prints `<status>\0<path>\0` per file; without renames a moved file reads as added.
            fields = git(self.ledger.repo, "diff", "--no-renames", "--ignore-submodules", "--name-status", "-z",
                         "--diff-filter=AMT", commit, self.tip).split("\0")
            statuses = dict(zip(fields[1::2], fields[::2]))
            # An added file has no line at commit.
            self.lines.update({(commit, path): frozenset() for path, status in statuses.items() if status == "A"})
            self.changed[commit] = tuple(statuses)
        return self.changed[commit]

    def lines_at(self, commit: str, path: str) -> frozenset[str]:
        """The stripped lines of path at commit, a file there."""
        key = (commit, path)
        if key not in self.lines:
            self.lines[key] = frozenset(line.strip() for line in file_text(self.ledger.repo, commit, path).splitlines())
        return self.lines[key]


def _decision_for_completion(issue: Path, proposals: ProposalReader) -> Issue:
    if proposal_issue.moved() or not staff.is_owner():
        return proposals.read(issue)
    return Issue(issue, frontmatter(issue, keys=frozenset({
        "status", "tags", "style_rule", "style_crate", "style_rule_blob", "style_answer", "style_answer_words", "unit",
    })))


def _decision_can_close(decision: Issue) -> bool:
    return (is_decision(decision) and decision.value("status") == "open"
            and isinstance(decision_answer(decision), ApprovedDecision))


def close_finished_decision(ledger: style_ledger.Ledger, issue: Path) -> bool:
    """Close an open, approved decision when every one of its findings is built, waived or withdrawn. True when it closes.

    The findings it reads leave out the withdrawn ones, so they count as resolved, and a decision whose findings
    are all withdrawn is left to the withdrawal, whose reason names the judgment rows. A legacy proposal issue is
    not a decision, so it stays open for migrate.
    """
    proposals = ProposalReader((issue,))
    if not proposals.exists(issue):
        return False
    decision = _decision_for_completion(issue, proposals)
    if not _decision_can_close(decision):
        return False
    findings = issue_findings(ledger, decision)
    if not findings or left_to_build(findings):
        return False
    tickets = ledger.merged_proposal_ticket_ids(_record_path(decision))
    if tickets:
        reason = BUILT_REASON + ", ".join(tickets)
    else:
        # Refill waives a finding whose file is gone, so nothing was built. A plain merge or the declaration step
        # builds a finding with no ticket, so the synced commit holds its change.
        commit = ledger.synced_commit()
        paths = tuple(sorted({item.path for item in findings}))
        removed = sorted(set(paths) - files_at(ledger.repo, commit, paths))
        if removed:
            reason = NOTHING_LEFT_REASON + f"{', '.join(removed)} not in synced commit {commit}"
        elif any(isinstance(item.state, style_ledger.Built) for item in findings):
            reason = BUILT_REASON + f"synced commit {commit}"
        else:
            reason = NOTHING_LEFT_REASON + "every finding is waived"
    proposal_command("close", str(issue), "--reason", reason)
    print(f"closed {issue}: {reason}")
    return True


def _completion_issue_stamp(issue: Path) -> str:
    try:
        if not new_records.list_path(issue) and proposal_issue.moved() and issue.is_file():
            sources: list[Path] = []
            _ = proposal_issue.read_proposal(issue, sources=sources)
            issue = sources[0]
        stamp = record_store.file_stamp(issue)
    except OSError:
        return ""
    if not stat.S_ISREG(stamp[0]) or not os.access(issue, os.R_OK):
        return ""
    return repr(stamp)


def _completion_candidates(ledger: style_ledger.Ledger) -> tuple[list[tuple[str]], bool]:
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        reply = _proposal_request({"operation": "completion", "ledger": str(ledger.database)}, "ticket-work")
        try:
            merged = reply.get("merged")
            if not isinstance(merged, bool):
                raise style_reader.ReaderError("missing merge status")
            return [(json_text(path),) for path in json_list(reply.get("issues"))], merged
        except style_reader.ReaderError as error:
            raise style_ledger.LedgerError(f"invalid completion plan: {error}") from error
    # Only proposals with resolved findings can close. The writer checks the current state before closing.
    with closing(sqlite3.connect(ledger.database.resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=style_ledger.BUSY_TIMEOUT_SECONDS)) as connection:
        candidates = cast(list[tuple[str]], connection.execute(
            "SELECT proposal FROM held_findings WHERE proposal<>'' AND state<>'withdrawn' "
            + "GROUP BY proposal HAVING MIN(state IN ('built','waived')) ORDER BY proposal"
        ).fetchall())
        merged = connection.execute(
            "SELECT 1 FROM tickets WHERE kind='proposal' AND state='merged' LIMIT 1"
        ).fetchone() is not None
    return candidates, merged


def complete(ledger: style_ledger.Ledger) -> None:
    candidates, merged = _completion_candidates(ledger)
    current = ProposalFiles.LIVE if staff.is_owner() else live_proposals()
    if not isinstance(current, ProposalFiles):
        # One question to natedev leaves only the decisions that can close.
        candidates = [(path,) for path, in candidates
                      if path in current and _decision_can_close(Issue(Path(path), current[path]["fields"]))]
    memo = ledger.database.with_name("proposal-completion-v1.json")
    try:
        stored = cast(dict[str, object], json.loads(memo.read_text()))
        previous = {key: value for key, value in stored.items() if isinstance(value, str)}
    except (AttributeError, OSError, ValueError):
        previous = {}
    checked: dict[str, str] = {}
    closed = False
    for (path,) in candidates:
        issue = Path(path)
        key = "issue:" + path
        # A file of the Mac does not show a change of the List.
        stamp = _completion_issue_stamp(issue) if isinstance(current, ProposalFiles) else ""
        if stamp and previous.get(key) == stamp:
            checked[key] = stamp
            continue
        closed_now = close_finished_decision(ledger, issue)
        closed |= closed_now
        if closed_now and stamp:
            stamp = _completion_issue_stamp(issue)
        if stamp:
            decision = _decision_for_completion(issue, ProposalReader((issue,)))
            if decision.value("status") and not _decision_can_close(decision) and stamp == _completion_issue_stamp(issue):
                checked[key] = stamp

    if closed or merged:
        ranking = _ranking_inputs() if merged and not closed else ""
        # A failed renumber leaves no new proof, so a merged build retries it.
        if not ranking or ranking != previous.get("ranking"):
            verified = renumber(remember=True)
            ranking = verified if isinstance(verified, str) else ""
        if ranking:
            checked["ranking"] = ranking
    if checked != previous:
        try:
            style_ledger.atomic_write(memo, json.dumps(checked, sort_keys=True).encode())
        except OSError:
            # The next refill can repeat the checks if the memo cannot be saved.
            pass


def decline(ledger: style_ledger.Ledger, issue: Path, words: str) -> None:
    # The answer goes first, so a stop after it never leaves an approved decision with its findings waived.
    if decision_answer(read_proposal(issue)) != DeclinedDecision(words):
        proposal_command("decline-answer", str(issue), "--words", words)
    filed = tuple(finding.finding_id for finding in issue_findings(ledger, issue)
                  if isinstance(finding.state, style_ledger.Filed))
    for finding_id, outcome in ledger.decline_findings(filed, words, style_ledger.WaiveByPerson("user")).items():
        if isinstance(outcome, style_ledger.InputChangedSinceJudged):
            print(f"not re-recorded {finding_id}: input changed since judged")
    if read_proposal(issue).fields.get("status") != ["closed"]:
        proposal_command("close", str(issue), "--reason", f"declined: {words}")
    renumber()


def unwaive(ledger: style_ledger.Ledger, proposals: Path, names: tuple[str, ...], person: style_ledger.WaiveUndoneBy) -> None:
    """Set waived findings back to unfiled. Refuse all of them when a declined decision would waive one again at the next file."""
    owner = _configured_style_owner(ledger.repo)
    directories = workspace_directories(ledger)
    findings = ledger.named_held(names)
    decisions = find_decisions(proposals, (decision_key(finding, directories) for finding in findings), owner=owner)
    current = ProposalReader(issue for issue in decisions.values() if isinstance(issue, Path))
    for finding in findings:
        issue = decisions[decision_key(finding, directories)]
        if isinstance(issue, Path) and isinstance(decision_answer(current.read(issue)), DeclinedDecision):
            raise style_ledger.LedgerError(
                f"{finding.finding_id}: declined decision {issue} waives it again at the next file; answer the decline again first")
    for finding_id in ledger.unwaive_held(names, person):
        print(f"unwaived {finding_id} by {person.by}")


def sites(ledger: style_ledger.Ledger, issue: Path) -> None:
    """Print every finding filed to the issue with its state, the withdrawn ones too."""
    issue = ledger_path(issue)
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        reply = _proposal_request({"operation": "proposal_sites", "ledger": str(ledger.database),
                                   "issue": str(issue)}, "ticket-work")
        try:
            for line in map(json_text, json_list(reply.get("sites"))):
                print(line)
        except style_reader.ReaderError as error:
            raise style_ledger.LedgerError(f"invalid proposal sites: {error}") from error
        return
    for finding in ledger.proposal_findings(issue):
        print(f"{finding.finding_id} {style_ledger.held_state_name(finding.state)} {finding.path}:{finding.line}\nBefore: {finding.before}\nAfter: {finding.after}")


def _candidate_groups(ledger: style_ledger.Ledger) -> dict[str, list[style_ledger.RuleCandidate]]:
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        reply = _proposal_request({"operation": "candidates", "ledger": str(ledger.database)}, "ticket-work")
        try:
            return {idea: [style_ledger.RuleCandidate(json_text(row["ticket"]), json_text(row["unit"]), json_text(row["path"]),
                                                      json_integer(row["line"]), idea, json_text(row["created_at"]))
                           for row in map(json_object, json_list(items))]
                    for idea, items in json_object(reply["groups"]).items()}
        except (KeyError, style_reader.ReaderError) as error:
            raise style_ledger.LedgerError(f"invalid rule candidates: {error}") from error
    groups: dict[str, list[style_ledger.RuleCandidate]] = defaultdict(list)
    for candidate in ledger.rule_candidates():
        groups[candidate.idea].append(candidate)
    return groups


def candidates(ledger: style_ledger.Ledger) -> None:
    groups = _candidate_groups(ledger)
    unavailable: set[str] = set()
    for idea, items in sorted(groups.items()):
        print(idea)
        for item in items:
            try:
                owner = ledger.unit_name(item.unit)
            except style_ledger.LedgerError as error:
                if item.ticket not in unavailable:
                    print(f"anomaly: ticket {item.ticket}: " + " ".join(str(error).splitlines()))
                    unavailable.add(item.ticket)
                continue
            print(f"  {item.path}:{item.line} — {item.ticket} ({owner})")


def drop_candidate(ledger: style_ledger.Ledger, idea: str) -> None:
    print(f"dropped {ledger.drop_candidates(idea)} candidates")


@dataclass(frozen=True)
class LegacyIssue:
    issue: Issue
    # Only the findings that this migration takes from the issue.
    owned: tuple[style_ledger.HeldFinding, ...]


def off_rule_issues(ledger: style_ledger.Ledger, proposals: Path) -> tuple[Path, ...]:
    """The open issues that a style unit filed by hand through `/issue`, by name. Migrate never writes them."""
    from scripts.style.add_style import configured_style_production

    proposer = configured_style_production(ledger.repo).name
    owner = staff_reference(proposer, "showrunner")
    filers = {owner.id, *(row.id for row in staff.snapshot().find(kind="unit", parent=owner.id))}
    named = frozenset(ledger.proposal_paths())
    # An issue that lists findings is an old style issue, and migrate takes it.
    return tuple(issue.path for issue in _open_store_issues(proposals, "issue", owner=owner.id)
                 if issue.value("proposed_by") in filers and not issue.path.name.startswith("style ")
                 and not issue.fields.get("style_findings") and issue.path not in named)


@dataclass(frozen=True)
class NewDecision:
    """The decision does not exist yet. It takes each field that all its old issues agree on."""
    inherited: Mapping[str, str]


@dataclass(frozen=True)
class DecisionMove:
    """One decision and the findings that move into it."""
    key: DecisionKey
    issue: Path
    findings: tuple[style_ledger.HeldFinding, ...]
    join: NewDecision | JoinAction
    # The findings that take the decision's answer.
    pending: tuple[str, ...]
    # The count of findings that no earlier run moved.
    move_count: int


@dataclass(frozen=True)
class OldIssueClose:
    issue: Path
    reason: str


@dataclass(frozen=True)
class ResumeMigration:
    """Migrate takes the findings filed to each old issue, and again those an earlier run that stopped moved."""


@dataclass(frozen=True)
class FileBuiltAgain:
    """Reopen takes the built findings that are not in the code, and the findings still filed to the issue."""
    # Each built finding that reopen files again, with why.
    refilings: Mapping[str, style_ledger.PersonReading]


MoveScope = ResumeMigration | FileBuiltAgain


@dataclass(frozen=True)
class MovePlan:
    """What a move of old issues' findings into their decisions writes. Making the plan writes nothing."""
    sources: tuple[LegacyIssue, ...]
    moves: tuple[DecisionMove, ...]
    closes: tuple[OldIssueClose, ...]
    # Built findings that are not in the code, with why. The move files them again before it moves them.
    refile: Mapping[str, style_ledger.PersonReading]
    # Each old issue that keeps its findings, with the reason.
    refusals: tuple[str, ...]
    # The decision of each finding that the move takes from an old issue.
    decisions: Mapping[str, Path]
    # The refused and kept lines of the old issues, in order.
    issue_lines: tuple[str, ...]
    # The bare duplicates that leave their old issue as withdrawn rows of the decision that holds their qualified finding.
    duplicates: tuple[style_ledger.BareDuplicate, ...] = ()


def _migration_selection(issues: list[Issue], findings: Mapping[str, style_ledger.HeldFinding],
                         moved: Mapping[Path, dict[str, Path]], holding: Mapping[Path, style_ledger.TicketRecord],
                         open_ids: set[str], directories: tuple[str, ...], scope: MoveScope) -> dict[Path, dict[str, DecisionKey] | str]:
    requests: list[dict[str, object]] = []
    sites: dict[str, dict[str, str]] = {}
    for issue in issues:
        ids = list(dict.fromkeys(issue.fields.get("style_findings", [])))
        if not ids:
            continue
        ticket = holding.get(issue.path)
        requests.append({"path": str(issue.path), "ids": ids, "moved": sorted(moved[issue.path]),
                         "holding": f"{ticket['id']} ({ticket['state']})" if ticket else ""})
        for identity in ids:
            if identity in findings:
                item = findings[identity]
                sites[identity] = {"path": item.path, "rule": item.rule, "blob": item.rule_blob,
                                   "filed": str(item.state.proposal) if isinstance(item.state, style_ledger.Filed) else "",
                                   "build": item.build_ticket.ticket if isinstance(item.build_ticket, style_ledger.BuildTicket) else ""}
    if not requests:
        return {}
    reply = _proposal_request({"operation": "migration", "directories": directories, "resume": isinstance(scope, ResumeMigration),
                               "issues": requests, "findings": sites, "open": sorted(open_ids),
                               "refile": sorted(scope.refilings) if isinstance(scope, FileBuiltAgain) else []}, "ticket-work")
    selected: dict[Path, dict[str, DecisionKey] | str] = {}
    try:
        for path in moved:
            result = json_object(reply[str(path)])
            if result["status"] == "refused":
                selected[path] = json_text(result["reason"])
            elif result["status"] == "accepted":
                keys: dict[str, DecisionKey] = {}
                for identity, destination in json_object(result["taken"]).items():
                    key = json_object(destination)
                    keys[identity] = DecisionKey(json_text(key["rule"]), json_text(key["member"]), json_text(key["blob"]))
                selected[path] = keys
            else:
                raise style_ledger.LedgerError(f"{path}: invalid migration status")
    except (KeyError, style_reader.ReaderError) as error:
        raise style_ledger.LedgerError(f"invalid migration selection: {error}") from error
    return selected


def plan_moves(ledger: style_ledger.Ledger, proposals: Path, issues: list[Issue], scope: MoveScope) -> MovePlan:
    """Plan the move of the findings scope takes from each old issue into their decisions, and each open issue's close."""
    owner = _configured_style_owner(ledger.repo)
    all_findings = {finding.finding_id: finding for finding in ledger.held_findings(style_ledger.AllHeldFindings())}
    open_tickets = tuple(ticket for ticket in ledger.proposal_tickets()
                         if ticket["state"] not in style_ledger.FINAL_TICKET_STATES)
    holding = {issue: ticket for ticket in open_tickets for issue in ledger.ticket_proposals(ticket["id"])}
    open_ids = {ticket["id"] for ticket in open_tickets}
    refile: Mapping[str, style_ledger.PersonReading] = scope.refilings if isinstance(scope, FileBuiltAgain) else {}
    directories = workspace_directories(ledger)
    lines: list[str] = []
    refusals: list[str] = []
    sources: list[LegacyIssue] = []
    keys: dict[str, DecisionKey] = {}
    origin: dict[str, Issue] = {}
    moved_before: set[str] = set()
    history: dict[Path, dict[str, Path]] = {
        issue.path: ledger.moved_findings(issue.path) if isinstance(scope, ResumeMigration) else {}
        for issue in issues if issue.fields.get("style_findings")}
    rust = style_config.ticket_source() is style_config.ReaderSource.RUST
    selections = _migration_selection(issues, all_findings, history, holding, open_ids, directories, scope) if rust else {}
    for issue in issues:
        identities = tuple(dict.fromkeys(issue.fields.get("style_findings", [])))
        if not identities:
            continue
        moved = history[issue.path]
        if rust:
            selection = selections[issue.path]
        else:
            taken = frozenset(identity for identity in identities if identity in moved or identity in refile or (
                identity in all_findings and isinstance(state := all_findings[identity].state, style_ledger.Filed)
                and state.proposal == issue.path))
            # Migrate leaves an old issue whole while any of its findings is being built; reopen looks only at what it takes.
            checked = identities if isinstance(scope, ResumeMigration) else tuple(sorted(taken))
            if issue.path in holding:
                ticket = holding[issue.path]
                selection = f"live build ticket {ticket['id']} ({ticket['state']})"
            elif any(identity not in all_findings for identity in identities):
                selection = "unknown findings"
            elif any(isinstance(build := all_findings[identity].build_ticket, style_ledger.BuildTicket)
                     and build.ticket in open_ids for identity in checked):
                selection = "live build ticket"
            else:
                selection = {identity: decision_key(all_findings[identity], directories) for identity in taken}
        if isinstance(selection, str):
            refusals.append(f"{issue.path}: {selection}")
            lines.append(f"refused {refusals[-1]}")
            continue
        owned: list[style_ledger.HeldFinding] = []
        for identity in identities:
            finding = all_findings[identity]
            if identity in selection:
                owned.append(finding)
                keys[identity] = selection[identity]
                origin[identity] = issue
            else:
                lines.append(f"kept {identity}: {style_ledger.held_state_name(finding.state)}, not filed to {issue.path}")
        moved_before.update(moved)
        sources.append(LegacyIssue(issue, tuple(owned)))
    groups: dict[DecisionKey, list[style_ledger.HeldFinding]] = defaultdict(list)
    for source in sources:
        for finding in source.owned:
            groups[keys[finding.finding_id]].append(finding)
    moves: list[DecisionMove] = []
    duplicates: list[style_ledger.BareDuplicate] = []
    decisions = find_decisions(proposals, sorted(groups), owner=owner)
    current = ProposalReader(issue for issue in decisions.values() if isinstance(issue, Path))
    for key, grouped in sorted(groups.items()):
        existing = decisions[key]
        issue = existing.requested if isinstance(existing, DecisionNotFiled) else existing
        # Match bare duplicates against findings in the destination and in the move.
        held = issue_findings(ledger, existing) if isinstance(existing, Path) else ()
        dropped = bare_duplicates(tuple(grouped), held + tuple(grouped))
        duplicates.extend(style_ledger.BareDuplicate(finding_id, qualified, issue) for finding_id, qualified in dropped.items())
        findings = [finding for finding in grouped if finding.finding_id not in dropped]
        join: NewDecision | JoinAction
        if isinstance(existing, Path):
            # Check the answer even when every finding is a duplicate.
            join = join_action(ledger, current.read(existing))
            if not findings:
                continue
        else:
            origins = sorted({origin[finding.finding_id].path: origin[finding.finding_id] for finding in findings}.values(),
                             key=lambda item: item.path)
            join = NewDecision({name: origins[0].value(name) for name in sorted(INHERITED_FIELDS)
                                if origins[0].value(name) and all(item.value(name) == origins[0].value(name) for item in origins)})
        # A finding still filed has not yet taken the decision's answer.
        pending = tuple(finding.finding_id for finding in findings
                        if isinstance(finding.state, style_ledger.Filed) or finding.finding_id in refile)
        moves.append(DecisionMove(key, issue, tuple(findings), join, pending,
                                  sum(finding.finding_id not in moved_before for finding in findings)))
    decisions = {finding.finding_id: move.issue for move in moves for finding in move.findings}
    closes = move_closes(sources, decisions, duplicates)
    dropped_ids = {duplicate.finding_id for duplicate in duplicates}
    return MovePlan(tuple(sources), tuple(moves), tuple(closes),
                    {finding_id: reading for finding_id, reading in refile.items() if finding_id not in dropped_ids},
                    tuple(refusals), decisions, tuple(lines), tuple(sorted(duplicates, key=lambda item: item.finding_id)))


def move_closes(sources: Iterable[LegacyIssue], decisions: Mapping[str, Path],
                duplicates: Iterable[style_ledger.BareDuplicate]) -> tuple[OldIssueClose, ...]:
    destinations = dict(decisions)
    destinations.update((duplicate.finding_id, duplicate.decision) for duplicate in duplicates)
    closes: list[OldIssueClose] = []
    for source in sources:
        # Keep the close reason when Reopen repairs a closed issue.
        if source.issue.value("status") != "open":
            continue
        names = sorted({destinations[finding.finding_id].name for finding in source.owned})
        closes.append(OldIssueClose(source.issue.path, "merged into " + ", ".join(names) if names else "no filed findings"))
    return tuple(closes)


def run_moves(ledger: style_ledger.Ledger, proposals: Path, parent: str, plan: MovePlan,
              say: Callable[[str], None], *, dry_run: bool) -> MovePlan:
    """Run the planned moves and return their actual paths.

    A built decision opens before any finding moves into it, so a stop never leaves a pending finding in a closed decision.
    """
    writer = decision_writer(ledger, proposals, parent)
    # A decision that this run creates names the run's parent. A refresh keeps the parent that any other decision
    # names, read here before the first write.
    created = {move.issue for move in plan.moves if isinstance(move.join, NewDecision)}
    targets = sorted(set(plan.decisions.values()))
    current = ProposalReader(issue for issue in targets if issue not in created)
    refreshers = {issue: writer if issue in created else replace(writer, parent=decision_parent(current.read(issue)))
                  for issue in targets}
    for line in plan.issue_lines:
        say(line)
    filed_paths: dict[Path, Path] = {}
    for move in plan.moves:
        issue = move.issue
        if isinstance(move.join, NewDecision):
            if not dry_run:
                issue = writer.create(move.key, move.findings, move.join.inherited)
                if issue != move.issue:
                    filed_paths[move.issue] = issue
            say(f"create {issue}")
        say(f"move {move.move_count} findings to {issue}")
        if isinstance(move.join, WaiveWithAnswer):
            say(f"waive {len(move.pending)} findings in {move.issue}: declined: {move.join.words}")
        elif isinstance(move.join, ReopenBuiltDecision) and move.pending:
            say(f"reopen {move.issue}")
            if not dry_run:
                apply_answer(ledger, move.issue, move.join, move.pending)
    if filed_paths:
        decisions = {finding: filed_paths.get(issue, issue) for finding, issue in plan.decisions.items()}
        duplicates = tuple(replace(item, decision=filed_paths.get(item.decision, item.decision))
                           for item in plan.duplicates)
        moves = tuple(replace(move, issue=filed_paths.get(move.issue, move.issue)) for move in plan.moves)
        plan = replace(plan, moves=moves, decisions=decisions, duplicates=duplicates,
                       closes=move_closes(plan.sources, decisions, duplicates))
    for duplicate in plan.duplicates:
        say(duplicate_line(duplicate))
    if not dry_run:
        destinations = dict.fromkeys([*(move.issue for move in plan.moves),
                                      *(duplicate.decision for duplicate in plan.duplicates)])
        for issue in destinations:
            confirm_list_report(issue, proposals, owner=writer.owner)
        if plan.refile:
            ledger.return_to_filed(plan.refile)
        for source in plan.sources:
            moving = {finding.finding_id: plan.decisions[finding.finding_id] for finding in source.owned
                      if finding.finding_id in plan.decisions}
            if moving:
                ledger.move_issue_findings(source.issue.path, moving)
        if plan.duplicates:
            ledger.withdraw_duplicates(plan.duplicates)
        for move in plan.moves:
            if isinstance(move.join, WaiveWithAnswer):
                apply_answer(ledger, move.issue, move.join, move.pending)
        current = ProposalReader(filed_paths.get(requested, requested) for requested in refreshers)
        for requested, refresher in refreshers.items():
            refresher.refresh(current.read(filed_paths.get(requested, requested)))
    for close in plan.closes:
        say(f"close {close.issue}: {close.reason}")
        if not dry_run:
            proposal_command("close", str(close.issue), "--reason", close.reason)
    return plan


def migrate(ledger: style_ledger.Ledger, proposals: Path, parent: str, *, dry_run: bool = False) -> None:
    owner = _configured_style_owner(ledger.repo)
    plan = plan_moves(ledger, proposals, list(_open_store_issues(proposals, "style", owner=owner)), ResumeMigration())
    _ = run_moves(ledger, proposals, parent, plan, print, dry_run=dry_run)
    off_rule = off_rule_issues(ledger, proposals)
    for issue in off_rule:
        print(f"skipped: off-rule {issue}")
    created = sum(isinstance(move.join, NewDecision) for move in plan.moves)
    moved = sum(move.move_count for move in plan.moves)
    print(f"totals: create {created}, move {moved}, close {len(plan.closes)}, off-rule {len(off_rule)}")


@dataclass(frozen=True)
class CheckOnly:
    """Reopen files again only the built findings that the applied check finds not in the code."""


@dataclass(frozen=True)
class PersonRead:
    """A person read the code of the named built findings in place of the applied check.

    Reopen files each not_applied finding again and keeps each applied finding built. Each name is a finding id
    or a unique prefix of one.
    """
    by: str
    not_applied: tuple[str, ...]
    applied: tuple[str, ...]


ReopenReading = CheckOnly | PersonRead
CHECK_ONLY = CheckOnly()


@dataclass(frozen=True)
class PersonVerdicts:
    """The built findings of one issue that a person read, by verdict, each with the person's reading."""
    not_applied: Mapping[str, style_ledger.ReadByPerson]
    applied: Mapping[str, style_ledger.ReadByPerson]


@dataclass(frozen=True)
class Reopening:
    """What reopen does to one issue."""
    filed_again: tuple[style_ledger.HeldFinding, ...]
    # The built findings that a person found applied in this run.
    applied: tuple[style_ledger.HeldFinding, ...]
    # The built renames that the applied check cannot judge and no person read. A person reads each one.
    unchecked_renames: tuple[style_ledger.HeldFinding, ...]
    # The built findings that are not renames, which the applied check never judges.
    unjudged_restructures: tuple[style_ledger.HeldFinding, ...]


@dataclass(frozen=True)
class ReopenSweep:
    """What reopen --all leaves to a person: the issues it skipped and the count of built findings it cannot check."""
    skipped: tuple[Path, ...]
    unchecked_renames: int


def reopen(ledger: style_ledger.Ledger, issue: Path, parent: str, *, reading: ReopenReading = CHECK_ONLY,
           dry_run: bool = False) -> tuple[style_ledger.HeldFinding, ...]:
    """Set each built rename of the issue that is not in the synced code back to filed, in an approved decision.

    Every refusal comes before the first write. Returns the built renames that the applied check cannot judge.
    """
    result = file_unapplied_again(ledger, issue, parent, reading, dry_run=dry_run)
    if not result.filed_again and not result.applied and not result.unchecked_renames:
        # The check never judges a restructure, so it cannot say that one is applied.
        print(f"nothing to reopen: every checked finding is applied; restructure not checked {len(result.unjudged_restructures)}"
              if result.unjudged_restructures else "nothing to reopen: every built finding is applied")
    elif result.filed_again and not dry_run:
        renumber()
    return result.unchecked_renames


def _decision_text(decision: Issue) -> str:
    if decision.value("record_type") == "proposal" and "body" in decision.fields:
        return decision.value("body")
    return decision.path.read_text()


def old_issue_parent(issue: Issue, given: str) -> str:
    """The parent that the old issue's Parent line names, else the given parent."""
    match = PARENT_LINE.search(_decision_text(issue))
    if match is not None:
        return match[1]
    if not given:
        raise style_ledger.LedgerError("no Parent line; pass --parent")
    return given


def reopen_all(ledger: style_ledger.Ledger, given_parent: str, *, dry_run: bool = False) -> ReopenSweep:
    """Reopen each approved decision and old issue that holds a built finding, then print the totals.

    An old issue takes the parent its Parent line names, else given_parent. Each issue that the sweep
    leaves out or reopen refuses prints a skip line and the others go on.
    """
    built = {finding.state.proposal for finding in ledger.held_findings(style_ledger.HeldFindingsInState("built"))
             if isinstance(finding.state, style_ledger.Built)}
    reopened = 0
    filed_again = 0
    unchecked_renames = 0
    unjudged_restructures = 0
    skipped: list[Path] = []
    proposals = ProposalReader(built)
    for issue in sorted(built):
        try:
            if not proposals.exists(issue):
                raise style_ledger.LedgerError("missing file")
            source = proposals.read(issue)
            answer = decision_answer(source)
            if not isinstance(answer, ApprovedDecision):
                raise style_ledger.LedgerError("closed without answer" if isinstance(answer, UnansweredDecision)
                                               and source.value("status") == "closed" else "not approved")
            # A decision moves no finding, so it needs no parent.
            parent = "" if is_decision(source) else old_issue_parent(source, given_parent)
            result = file_unapplied_again(ledger, issue, parent, CHECK_ONLY, dry_run=dry_run)
        except style_ledger.LedgerError as error:
            skipped.append(issue)
            print(skip_line(issue, error))
            continue
        reopened += bool(result.filed_again)
        filed_again += len(result.filed_again)
        unchecked_renames += len(result.unchecked_renames)
        unjudged_restructures += len(result.unjudged_restructures)
    if reopened and not dry_run:
        renumber()
    print(f"totals: reopen {reopened}, filed again {filed_again}, cannot check {unchecked_renames}, "
          + f"restructure not checked {unjudged_restructures}, skipped {len(skipped)}")
    return ReopenSweep(tuple(skipped), unchecked_renames)


def named_built_finding(issue: Path, findings: tuple[style_ledger.HeldFinding, ...], option: str,
                        name: str) -> style_ledger.HeldFinding:
    """The one built finding of the issue that name names; refuses a name that is not one."""
    matches = [finding for finding in findings if finding.finding_id.startswith(name)]
    if not matches:
        raise style_ledger.LedgerError(f"{issue}: no finding {name} in this issue")
    if len(matches) > 1:
        raise style_ledger.LedgerError(f"{issue}: {option} {name} matches {len(matches)} findings")
    finding, = matches
    if not isinstance(finding.state, style_ledger.Built):
        raise style_ledger.LedgerError(
            f"{issue}: finding {finding.finding_id} is {style_ledger.held_state_name(finding.state)}, not built")
    return finding


def person_verdicts(issue: Path, findings: tuple[style_ledger.HeldFinding, ...], reading: ReopenReading) -> PersonVerdicts:
    """The built findings of the issue that the person read, by verdict; refuses a name that is not one, or both."""
    if isinstance(reading, CheckOnly):
        return PersonVerdicts({}, {})
    reader = style_ledger.ReadByPerson(reading.by)
    not_applied = {named_built_finding(issue, findings, "--finding", name).finding_id: reader for name in reading.not_applied}
    applied = {named_built_finding(issue, findings, "--applied", name).finding_id: reader for name in reading.applied}
    both = sorted(not_applied.keys() & applied.keys())
    if both:
        raise style_ledger.LedgerError(f"{issue}: finding {both[0]} is both --finding and --applied")
    return PersonVerdicts(not_applied, applied)


def _reopen_plan(ledger: style_ledger.Ledger, issue: Path, findings: tuple[style_ledger.HeldFinding, ...],
                 verdicts: PersonVerdicts, decision: bool, commit: str) -> Reopening:
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        rows: list[dict[str, object]] = [{"id": item.finding_id, "state": style_ledger.held_state_name(item.state),
                 "settled": isinstance(item.reading, style_ledger.ReadByPerson), "rename": item.kind == "rename",
                 "verdict": ("not_applied" if item.finding_id in verdicts.not_applied else
                             "applied" if item.finding_id in verdicts.applied else "check_only"),
                 "proof": "pending"} for item in findings]
        payload = {"operation": "reopen", "decision": decision, "findings": rows}
        actions = _proposal_request(payload, "ticket-work")
        if "check" in actions.values():
            for row, item in zip(rows, findings, strict=True):
                if actions.get(item.finding_id) == "check":
                    proof = ledger.proposal_applied_check(item, commit)
                    row["proof"] = ("not_applied" if isinstance(proof, RenameNotApplied) else
                                    "unchecked" if isinstance(proof, NoAppliedCheck) else "other")
            actions = _proposal_request(payload, "ticket-work")
        groups: dict[str, list[style_ledger.HeldFinding]] = defaultdict(list)
        for item in findings:
            action = actions.get(item.finding_id)
            if action == "refuse":
                raise style_ledger.LedgerError(
                    f"{issue}: finding {item.finding_id}: the check finds the rename not applied; use --finding")
            if not isinstance(action, str) or action not in ("keep", "file_again", "record_applied", "unchecked_rename", "unjudged_restructure"):
                raise style_ledger.LedgerError(f"invalid reopen action for {item.finding_id}")
            groups[action].append(item)
        return Reopening(tuple(groups["file_again"]), tuple(groups["record_applied"]),
                         tuple(groups["unchecked_rename"]), tuple(groups["unjudged_restructure"]))
    unbuilt: list[style_ledger.HeldFinding] = []
    applied: list[style_ledger.HeldFinding] = []
    unchecked_renames: list[style_ledger.HeldFinding] = []
    unjudged_restructures: list[style_ledger.HeldFinding] = []
    def needs_check(item: style_ledger.HeldFinding) -> bool:
        if item.finding_id in verdicts.not_applied:
            return False
        if item.finding_id in verdicts.applied:
            return True
        if isinstance(item.state, style_ledger.Built):
            return not isinstance(item.reading, style_ledger.ReadByPerson)
        return not decision and isinstance(item.state, style_ledger.Filed)

    checks = ledger.proposal_applied_check(tuple(filter(needs_check, findings)), commit)
    for finding in findings:
        if finding.finding_id in verdicts.not_applied:
            unbuilt.append(finding)
            continue
        if finding.finding_id not in checks:
            continue
        check = checks[finding.finding_id]
        if finding.finding_id in verdicts.applied:
            if isinstance(check, RenameNotApplied):
                raise style_ledger.LedgerError(
                    f"{issue}: finding {finding.finding_id}: the check finds the rename not applied; use --finding")
            applied.append(finding)
            continue
        if isinstance(check, RenameNotApplied):
            unbuilt.append(finding)
        elif isinstance(check, NoAppliedCheck) and isinstance(finding.state, style_ledger.Built):
            (unchecked_renames if finding.kind == "rename" else unjudged_restructures).append(finding)
    return Reopening(tuple(unbuilt), tuple(applied), tuple(unchecked_renames), tuple(unjudged_restructures))


def file_unapplied_again(ledger: style_ledger.Ledger, issue: Path, parent: str, reading: ReopenReading, *,
                         dry_run: bool) -> Reopening:
    """File each built rename of the issue that is not in the synced code again, and each one a person found not applied.

    Record each built finding that a person found applied. Print a line for each finding filed again, for each
    finding a person found applied and for each built rename that the applied check cannot judge.
    Every refusal comes before the first write.
    """
    issue = ledger_path(issue)
    building = [ticket["id"] for ticket in ledger.proposal_tickets()
                if ticket["state"] not in style_ledger.FINAL_TICKET_STATES
                and issue in ledger.ticket_proposals(ticket["id"])]
    if building:
        raise style_ledger.LedgerError(f"{issue}: open ticket {building[0]} builds it")
    commit = ledger.synced_commit()
    # Until a sync takes in a merged ticket, the synced code lacks its renames.
    unsynced = ledger.unsynced_merges(issue)
    if unsynced:
        raise style_ledger.LedgerError(f"{issue}: merged ticket {unsynced[0]['id']} is not in synced commit "
                                       + f"{commit[:7]}; sync first")
    source = read_proposal(issue)
    if not isinstance(decision_answer(source), ApprovedDecision):
        raise style_ledger.LedgerError(f"{issue}: not approved")
    decision = is_decision(source)
    findings = issue_findings(ledger, source)
    verdicts = person_verdicts(issue, findings, reading)
    plan = _reopen_plan(ledger, issue, findings, verdicts, decision, commit)
    unbuilt, applied = plan.filed_again, plan.applied
    unchecked_renames = plan.unchecked_renames
    filed_again = file_again(ledger, source, parent, unbuilt, verdicts.not_applied, dry_run=dry_run) if unbuilt else ()
    if applied and not dry_run:
        ledger.record_person_applied(verdicts.applied)
    for finding in applied:
        print(f"applied {finding.finding_id} in {issue}: {finding.before} -> {finding.after} in {finding.path} "
              + f"by {verdicts.applied[finding.finding_id].by}: a person read the code")
    for finding in unchecked_renames:
        print(f"cannot check {finding.finding_id} in {finding.path}: {finding.before} -> {finding.after}; "
              + f"pass --finding {finding.finding_id} or --applied {finding.finding_id}")
    return replace(plan, filed_again=filed_again)


def file_again(ledger: style_ledger.Ledger, source: Issue, parent: str, unbuilt: tuple[style_ledger.HeldFinding, ...],
               readings: Mapping[str, style_ledger.ReadByPerson], *, dry_run: bool) -> tuple[style_ledger.HeldFinding, ...]:
    """File the findings again in an approved decision and print a line for each; refusals come before the first write.

    A bare duplicate of a qualified finding in its decision is dropped, not filed again. Returns the findings filed again.
    """
    issue = source.path
    decision = is_decision(source)
    built: dict[str, style_ledger.PersonReading] = {
        finding.finding_id: readings.get(finding.finding_id, style_ledger.NotReadByPerson())
        for finding in unbuilt if isinstance(finding.state, style_ledger.Built)}
    dropped: tuple[style_ledger.BareDuplicate, ...] = ()
    if decision:
        decisions = {finding.finding_id: issue for finding in unbuilt}
        if not dry_run:
            # Open the decision first: a stop before the findings are filed again leaves it built, so complete closes it.
            if source.value("status") != "open":
                proposal_command("reopen", str(issue))
            confirm_list_report(issue, issue.parent, owner=_configured_style_owner(ledger.repo))
            ledger.return_to_filed(built)
    else:
        listed = set(source.fields.get("style_findings", []))
        missing = sorted(finding.finding_id for finding in unbuilt if finding.finding_id not in listed)
        if missing:
            raise style_ledger.LedgerError(f"{issue}: style_findings does not list {', '.join(missing)}")
        plan = plan_moves(ledger, issue.parent, [source], FileBuiltAgain(built))
        if plan.refusals:
            raise style_ledger.LedgerError("; ".join(plan.refusals))
        # Every move of reopen carries pending findings, so each decision must take them with an approval.
        current = ProposalReader(move.issue for move in plan.moves if not isinstance(move.join, NewDecision))
        for move in plan.moves:
            if isinstance(move.join, NewDecision):
                continue
            answer = decision_answer(current.read(move.issue))
            if isinstance(answer, DeclinedDecision):
                raise style_ledger.LedgerError(f"{issue}: decision {move.issue} is declined")
            if isinstance(answer, UnansweredDecision):
                raise style_ledger.LedgerError(f"{issue}: decision {move.issue} has no answer")
        # Send the notices of a new decision to stderr.
        with redirect_stdout(sys.stderr):
            plan = run_moves(ledger, issue.parent, parent, plan, lambda _: None, dry_run=dry_run)
        decisions = plan.decisions
        dropped = plan.duplicates
    for duplicate in dropped:
        print(duplicate_line(duplicate))
    filed = tuple(finding for finding in unbuilt if finding.finding_id in decisions)
    for finding in filed:
        cause = (f"in {finding.path} by {readings[finding.finding_id].by}: a person read the code"
                 if finding.finding_id in readings else f"not applied in {finding.path}")
        print(f"filed again {finding.finding_id} in {decisions[finding.finding_id]}: "
              + f"{finding.before} -> {finding.after} {cause}")
    return filed


PARENT_LINE = re.compile(r"^Parent: (.+)$", re.MULTILINE)


def decision_parent(decision: Issue) -> str:
    """The parent that the decision's generated body names."""
    match = PARENT_LINE.search(_decision_text(decision))
    if match is None:
        raise style_ledger.LedgerError(f"{decision.path}: no Parent line")
    return match[1]


@dataclass(frozen=True)
class EmptiedDecisionClose:
    """An open decision that withdrawal leaves with no filed finding, and the reason it closes."""
    issue: Path
    reason: str


@dataclass(frozen=True)
class WithdrawalPlan:
    """What a withdrawal writes to the decisions. Making the plan writes nothing."""
    closes: tuple[EmptiedDecisionClose, ...]
    # The open decisions that keep a finding that is not withdrawn. Each refreshes its findings list.
    refreshes: tuple[Path, ...]


def plan_withdrawal(ledger: style_ledger.Ledger, pending: Mapping[str, tuple[Path, style_ledger.WithdrawnBy]]) -> WithdrawalPlan:
    """Plan the close or refresh of each open issue that holds a withdrawn finding, as if the pending rows were written.

    pending maps each filed finding to withdraw to its decision and the reason. An issue closes only when every one
    of its findings is withdrawn; one that keeps another finding is refreshed, and complete closes it when the rest
    are resolved. Findings that an earlier run withdrew count too, so a run that stopped before its closes ends on a
    rerun.
    """
    issues = {issue for issue, _ in pending.values()}
    issues.update(finding.state.proposal for finding in ledger.held_findings(style_ledger.HeldFindingsInState("withdrawn"))
                  if isinstance(finding.state, style_ledger.Withdrawn) and isinstance(finding.state.proposal, Path)
                  and isinstance(finding.state.by, (style_ledger.ExceptionVerdict, style_ledger.DeclarationGone, style_ledger.RuleBodyChanged)))
    closes: list[EmptiedDecisionClose] = []
    refreshes: list[Path] = []
    proposals = ProposalReader(issues)
    for issue in sorted(issues):
        if not proposals.exists(issue):
            continue
        decision = proposals.read(issue)
        if decision.fields.get("status") != ["open"]:
            continue
        findings = ledger.proposal_findings(_record_path(decision))
        if any(not isinstance(finding.state, style_ledger.Withdrawn) and finding.finding_id not in pending for finding in findings):
            if is_decision(decision):
                refreshes.append(issue)
            continue
        rows: dict[str, style_ledger.WithdrawnBy] = {finding.finding_id: finding.state.by for finding in findings
                                                     if isinstance(finding.state, style_ledger.Withdrawn)}
        rows.update((finding.finding_id, pending[finding.finding_id][1]) for finding in findings if finding.finding_id in pending)
        withdrawn = ", ".join(f"{finding_id} ({style_ledger.withdrawn_line(row)})" for finding_id, row in sorted(rows.items()))
        closes.append(EmptiedDecisionClose(issue, f"{NOTHING_LEFT_REASON}withdrawn: {withdrawn}"))
    return WithdrawalPlan(tuple(closes), tuple(refreshes))


def drop_duplicates(ledger: style_ledger.Ledger, *, dry_run: bool) -> tuple[Path, ...]:
    """Drop each bare duplicate of every open decision, then refresh the decision; print a line for each and the totals.

    A decision whose count still includes a row that an earlier run dropped also refreshes, so a run that stopped
    before its refresh ends on a rerun. A decision with a duplicate that an open ticket holds, or with no generated
    body, prints a skip line and is not written. Every refusal and each decision's parent come before the first
    write. Returns the skipped decisions.
    """
    open_ids = {ticket["id"] for ticket in ledger.proposal_tickets() if ticket["state"] not in style_ledger.FINAL_TICKET_STATES}
    planned: list[tuple[Issue, DecisionWriter, tuple[style_ledger.BareDuplicate, ...]]] = []
    writers: dict[Path, DecisionWriter] = {}
    skipped: list[Path] = []
    paths = ledger.proposal_paths()
    proposals = ProposalReader(paths)
    for path in paths:
        if not proposals.exists(path):
            continue
        decision = proposals.read(path)
        if not is_decision(decision) or decision.value("status") != "open":
            continue
        findings = issue_findings(ledger, decision)
        by_id = {finding.finding_id: finding for finding in findings}
        dropped = bare_duplicates(findings, findings)
        stale = decision.value("style_count") != str(len(findings)) and any(
            isinstance(finding.state, style_ledger.Withdrawn) and isinstance(finding.state.by, style_ledger.DuplicateOf)
            for finding in ledger.proposal_findings(_record_path(decision)))
        if not dropped and not stale:
            continue
        try:
            for finding_id in sorted(dropped):
                build = by_id[finding_id].build_ticket
                if isinstance(build, style_ledger.BuildTicket) and build.ticket in open_ids:
                    raise style_ledger.LedgerError(f"open ticket {build.ticket} holds {finding_id}")
            require_generated_body(decision)
            parent = decision_parent(decision)
        except (style_ledger.LedgerError, Refusal) as error:
            skipped.append(path)
            print(skip_line(path, error))
            continue
        if path.parent not in writers:
            writers[path.parent] = decision_writer(ledger, path.parent, "")
        planned.append((decision, replace(writers[path.parent], parent=parent),
                        tuple(style_ledger.BareDuplicate(finding_id, qualified, path) for finding_id, qualified in sorted(dropped.items()))))
    for decision, writer, duplicates in planned:
        for duplicate in duplicates:
            print(duplicate_line(duplicate))
        if not dry_run:
            if duplicates:
                ledger.withdraw_duplicates(duplicates)
            # The command prints only its own lines, as a dry run does; the notices of the refresh go to stderr.
            with redirect_stdout(sys.stderr):
                writer.refresh(decision)
    print(f"totals: drop {sum(len(duplicates) for _, _, duplicates in planned)}, skipped {len(skipped)}")
    return tuple(skipped)


def superseded_line(finding: style_ledger.HeldFinding, verdict: style_ledger.SupersedingJudgment | style_ledger.RuleBodyChanged) -> str:
    if isinstance(verdict, style_ledger.RuleBodyChanged):
        return f"{finding.finding_id} {finding.rule} {finding.path}:{finding.line}: {style_ledger.withdrawn_line(verdict)}"
    return (f"{finding.finding_id} {finding.rule} {finding.path}:{finding.line}: "
            + f"judgment {verdict.judgment_id} {verdict.verdict} under {verdict.rule_blob[:8]}")


def _withdrawal_plan(ledger: style_ledger.Ledger, pending: Mapping[str, object]) -> WithdrawalPlan:
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json") as supplied:
            arguments = ["--ledger", str(ledger.database)]
            if (proposals := live_proposals()) is not ProposalFiles.LIVE:
                json.dump(proposals, supplied)
                supplied.flush()
                arguments += ["--proposals", supplied.name]
            plan = _proposal_request(pending, "proposal-withdrawal", *arguments)
        if plan["schema"] != 1:
            raise style_reader.ReaderError("unknown withdrawal plan schema")
        return WithdrawalPlan(
            tuple(EmptiedDecisionClose(Path(json_text(row["issue"])), json_text(row["reason"]))
                  for row in map(json_object, json_list(plan["closes"]))),
            tuple(Path(json_text(path)) for path in json_list(plan["refreshes"])))
    except (KeyError, style_reader.ReaderError) as error:
        raise style_ledger.LedgerError(f"invalid withdrawal plan: {error}") from error


def run_withdrawal(writer: DecisionWriter, *, dry_run: bool) -> tuple[Path, ...]:
    """Apply the ledger's rule-body and newer-judgment withdrawal policy, then close or refresh filed decisions.

    Print one line per withdrawn and kept finding and per closed decision, then the totals. A dry run prints the
    same lines and writes nothing. A refresh keeps the parent that the decision names. A decision that cannot
    close or refresh prints a skip line and the others go on; returns those decisions.
    """
    ledger = writer.ledger
    withdrawal = (ledger.superseded_findings(writer.definitions) if dry_run
                  else ledger.withdraw_superseded(writer.definitions))
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        plan = _withdrawal_plan(ledger, {item.finding.finding_id: {
            "issue": str(item.finding.state.proposal),
            "reason": ({"kind": "rule_body_changed", "value": item.verdict.rule_blob}
                       if isinstance(item.verdict, style_ledger.RuleBodyChanged)
                       else {"kind": "exception_verdict", "value": item.verdict.judgment_id})}
            for item in withdrawal.withdrawn if isinstance(item.finding.state, style_ledger.Filed)})
    else:
        plan = plan_withdrawal(ledger, {item.finding.finding_id: (item.finding.state.proposal,
                       item.verdict if isinstance(item.verdict, style_ledger.RuleBodyChanged)
                       else style_ledger.ExceptionVerdict(item.verdict.judgment_id))
                                        for item in withdrawal.withdrawn if isinstance(item.finding.state, style_ledger.Filed)})
    for item in withdrawal.withdrawn:
        print(f"withdraw {superseded_line(item.finding, item.verdict)}")
    for kept in withdrawal.kept:
        print(f"kept {superseded_line(kept.finding, kept.verdict)}; open ticket {kept.ticket} builds it")
    skipped: list[Path] = []
    closed = False
    for close in plan.closes:
        print(f"close {close.issue}: {close.reason}")
        if not dry_run:
            try:
                proposal_command("close", str(close.issue), "--reason", close.reason)
                closed = True
            except (style_ledger.LedgerError, Refusal) as error:
                skipped.append(close.issue)
                print(skip_line(close.issue, error))
    if not dry_run:
        proposals = ProposalReader(plan.refreshes)
        for issue in plan.refreshes:
            try:
                decision = proposals.read(issue)
                replace(writer, parent=decision_parent(decision)).refresh(decision)
            except (style_ledger.LedgerError, Refusal) as error:
                skipped.append(issue)
                print(skip_line(issue, error))
    if closed:
        renumber()
    print(f"totals: withdraw {len(withdrawal.withdrawn)}, kept {len(withdrawal.kept)}, close {len(plan.closes)}")
    return tuple(skipped)


@dataclass(frozen=True)
class FollowRun:
    """What one declaration step read and wrote, the decisions it closed and the decisions it skipped."""
    reading: style_ledger.DeclarationReading
    closes: tuple[Path, ...]
    skipped: tuple[Path, ...]

    def count(self, kinds: type[style_ledger.DeclarationOutcome] | UnionType) -> int:
        return sum(isinstance(outcome, kinds) for outcome in self.reading.outcomes)

    def sites(self, kind: type[style_ledger.SiteEvidence]) -> int:
        return sum(isinstance(outcome, style_ledger.FindingSite) and isinstance(outcome.evidence, kind)
                   for outcome in self.reading.outcomes)


def follow_totals(run: FollowRun) -> str:
    return (f"totals: follow {run.count(style_ledger.DeclarationMoved) + run.sites(style_ledger.UnchangedSite)}, "
            + f"built {run.count(style_ledger.DeclarationRenamed)}, "
            + f"withdraw {run.count(style_ledger.DeclarationRemoved)}, "
            + f"left {run.count(style_ledger.DeclarationLeft) + run.sites(style_ledger.NeedsJudgment)}, "
            + f"kept {run.count(style_ledger.KeptForOpenBuild)}, close {len(run.closes)}")


# The outcomes that print a line: each one changes the finding, or names why the step leaves it.
DeclarationChange = (style_ledger.DeclarationMoved | style_ledger.DeclarationRemoved | style_ledger.DeclaredInSeveralFiles
                     | style_ledger.DeclaredInAnotherCrate | style_ledger.DeclarationRenamed | style_ledger.DeclarationGoneFromFile
                     | style_ledger.KeptForOpenBuild | style_ledger.TraitIdentityUncertain | style_ledger.OutsideRenameUnresolved
                     | style_ledger.StatementNotFollowed | style_ledger.FindingSite)


def follow_line(outcome: DeclarationChange, tip: str) -> str:
    """The line that names what the step does to the finding."""
    finding = outcome.finding
    render = FollowLine(finding.finding_id, finding.rule, finding.path, finding.line).render
    if isinstance(outcome, style_ledger.FindingSite):
        match outcome.evidence:
            case style_ledger.UnchangedSite(path, line):
                return render(FollowMessage.UNCHANGED, path=path, line=line)
            case style_ledger.NeedsJudgment(reason):
                return render(FollowMessage.NEEDS_JUDGMENT, reason=reason)
            case style_ledger.FilingEligibleWithoutHistory():
                return render(FollowMessage.FILING_ELIGIBLE_WITHOUT_HISTORY)
    match outcome:
        case style_ledger.OutsideRenameUnresolved():
            return render(FollowMessage.OUTSIDE_RENAME_UNRESOLVED, refusal=outcome.evidence)
        case style_ledger.DeclarationMoved():
            return render(FollowMessage.MOVED, declaration=outcome.declaration, path=outcome.path, line=outcome.line)
        case style_ledger.DeclarationRemoved():
            return render(FollowMessage.REMOVED, declaration=outcome.declaration,
                          reason=style_ledger.DeclarationGone(tip), outside=outcome.evidence)
        case style_ledger.DeclaredInSeveralFiles():
            return render(FollowMessage.DECLARED_IN_SEVERAL_FILES, declaration=outcome.declaration,
                          paths=outcome.paths, outside=outcome.evidence)
        case style_ledger.TraitIdentityUncertain():
            return render(FollowMessage.TRAIT_IDENTITY_UNCERTAIN, declaration=outcome.declaration)
        case style_ledger.StatementNotFollowed():
            return render(FollowMessage.STATEMENT_NOT_FOLLOWED, declaration=outcome.declaration,
                          path=outcome.path, reason=outcome.reason)
        case style_ledger.DeclaredInAnotherCrate():
            return render(FollowMessage.DECLARED_IN_ANOTHER_CRATE, declaration=outcome.declaration,
                          path=outcome.path, outside=outcome.evidence)
        case style_ledger.DeclarationRenamed():
            return render(FollowMessage.RENAMED, declaration=outcome.declaration, name=outcome.renamed.name,
                          path=outcome.path, line=outcome.line)
        case style_ledger.DeclarationGoneFromFile():
            return render(FollowMessage.GONE_FROM_FILE, declaration=outcome.declaration, outside=outcome.evidence)
        case style_ledger.KeptForOpenBuild():
            return render(FollowMessage.KEPT_FOR_OPEN_BUILD, ticket=outcome.ticket)


class FollowMessage(Enum):
    UNCHANGED = "follow {site} -> {path}:{line}: unchanged source site"
    NEEDS_JUDGMENT = "left {site}: needs judgment: {reason}"
    FILING_ELIGIBLE_WITHOUT_HISTORY = "left {site}: eligible for filing without source history"
    OUTSIDE_RENAME_UNRESOLVED = "left {site}: {refusal}"
    MOVED = "follow {site} -> {path}:{line}: {declaration}"
    REMOVED = "withdraw {site}: {declaration} {reason}{outside_suffix}"
    DECLARED_IN_SEVERAL_FILES = "left {site}: {declaration} declared in {paths}{outside_suffix}"
    TRAIT_IDENTITY_UNCERTAIN = "left {site}: {declaration} trait identity uncertain"
    STATEMENT_NOT_FOLLOWED = "left {site}: {declaration} moved to {path}; {reason}"
    DECLARED_IN_ANOTHER_CRATE = "left {site}: {declaration} declared in another crate: {path}{outside_suffix}"
    RENAMED = "built {site}: {declaration} renamed to {name} in {path}:{line}"
    GONE_FROM_FILE = "left {site}: {declaration} declaration gone; waive it or declare it again{outside_suffix}"
    KEPT_FOR_OPEN_BUILD = "kept {site}: open ticket {ticket} builds it"


FollowMessageField = str | int | tuple[str, ...] | Declaration | style_ledger.DeclarationGone | style_ledger.OutsideRenameNotProven

_NO_OUTSIDE_EVIDENCE = style_ledger.NoOutsideEvidence()


@dataclass(frozen=True)
class FollowLine:
    finding_id: str
    rule: str
    path: str
    line: int

    def render(self, message: FollowMessage, *,
               outside: style_ledger.NoOutsideEvidence | style_ledger.OutsideRenameNotProven = _NO_OUTSIDE_EVIDENCE,
               **fields: FollowMessageField) -> str:
        """Render one follow message with fields from either selection reader."""
        suffix = style_ledger.outside_evidence_suffix(outside) if isinstance(outside, style_ledger.OutsideRenameNotProven) else ""
        site = f"{self.finding_id} {self.rule} {self.path}:{self.line}"
        return message.value.format(site=site, outside_suffix=suffix,
                                    **{name: _follow_message_field(field) for name, field in fields.items()})


def _follow_message_field(field: FollowMessageField) -> str | int:
    match field:
        case Declaration():
            return declaration_line(field)
        case style_ledger.DeclarationGone():
            return style_ledger.withdrawn_line(field)
        case style_ledger.OutsideRenameNotProven():
            return style_ledger.outside_evidence_line(field)
        case tuple():
            return ", ".join(field)
        case _:
            return field


def approved_decision(issue: Path) -> bool:
    """Whether issue is a decision file that the user approved."""
    return _is_approved(issue, ProposalReader((issue,)))


def _is_approved(issue: Path, proposals: ProposalReader) -> bool:
    return proposals.exists(issue) and isinstance(decision_answer(proposals.read(issue)), ApprovedDecision)


def approval_check(issues: Iterable[Path]) -> Callable[[Path], bool]:
    """Tell which of these decisions the user approved. natedev reads the decision at each call.

    The Mac asks natedev now and saves the answers. follow_declarations tells when it asks again.
    """
    if staff.is_owner():
        return approved_decision
    paths = tuple(issues)
    return SavedApprovals(lambda: partial(_is_approved, proposals=ProposalReader(paths)))


def filed_decisions(findings: Iterable[style_ledger.HeldFinding]) -> Iterator[Path]:
    return (finding.state.proposal for finding in findings if isinstance(finding.state, style_ledger.Filed))


def open_decision(issue: Path, proposals: ProposalReader) -> bool:
    if not proposals.exists(issue):
        return False
    decision = proposals.read(issue)
    return is_decision(decision) and decision.value("status") == "open"


def require_refreshable(decision: Issue) -> None:
    """Refuse a decision with no generated body or no Parent line."""
    require_generated_body(decision)
    _ = decision_parent(decision)


def unfiled_and_filed(ledger: style_ledger.Ledger) -> tuple[style_ledger.HeldFinding, ...]:
    return (*ledger.held_findings(style_ledger.HeldFindingsInState("unfiled")),
            *ledger.held_findings(style_ledger.HeldFindingsInState("filed")))


@dataclass(frozen=True)
class _FollowPlan:
    inspect: tuple[Path, ...]
    writes: frozenset[str]
    removed: Mapping[str, Path]


def _follow_change(outcome: style_ledger.DeclarationOutcome) -> str:
    match outcome:
        case style_ledger.DeclarationMoved():
            return "moved"
        case style_ledger.DeclarationRenamed():
            return "renamed"
        case style_ledger.DeclarationRemoved():
            return "removed"
        case style_ledger.FindingSite(evidence=style_ledger.UnchangedSite()):
            return "unchanged_site"
        case _:
            return "no_write"


def _follow_plan(reading: style_ledger.DeclarationReading) -> _FollowPlan:
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        rows = [{"id": item.finding.finding_id, "change": _follow_change(item),
                 "issue": str(item.finding.state.proposal) if isinstance(item.finding.state, style_ledger.Filed) else ""}
                for item in reading.outcomes]
        reply = _proposal_request({"operation": "follow", "outcomes": rows}, "ticket-work")
        try:
            return _FollowPlan(tuple(Path(json_text(path)) for path in json_list(reply["inspect"])),
                               frozenset(map(json_text, json_list(reply["writes"]))),
                               {key: Path(json_text(value)) for key, value in json_object(reply["removed"]).items()})
        except (KeyError, style_reader.ReaderError) as error:
            raise style_ledger.LedgerError(f"invalid follow plan: {error}") from error
    inspect = {outcome.finding.state.proposal for outcome in reading.outcomes
               if (isinstance(outcome, (style_ledger.DeclarationMoved, style_ledger.DeclarationRemoved))
                   or isinstance(outcome, style_ledger.FindingSite) and isinstance(outcome.evidence, style_ledger.UnchangedSite))
               and isinstance(outcome.finding.state, style_ledger.Filed)}
    writes = frozenset(outcome.finding.finding_id for outcome in reading.outcomes
                       if isinstance(outcome, (style_ledger.DeclarationMoved, style_ledger.DeclarationRenamed, style_ledger.DeclarationRemoved))
                       or isinstance(outcome, style_ledger.FindingSite) and isinstance(outcome.evidence, style_ledger.UnchangedSite))
    removed = {item.finding.finding_id: item.finding.state.proposal for item in reading.outcomes
               if isinstance(item, style_ledger.DeclarationRemoved) and isinstance(item.finding.state, style_ledger.Filed)}
    return _FollowPlan(tuple(sorted(inspect)), writes, removed)


def run_follow(writer: DecisionWriter, findings: Iterable[style_ledger.HeldFinding], *, dry_run: bool) -> FollowRun:
    """Move each finding whose declaration moved to one other file there, build each renamed finding of an approved
    decision, and withdraw each whose declaration is gone. Then close each open decision that has no finding left
    and refresh each other one that holds such a finding.

    Print one line per followed, built, withdrawn, left and kept finding and per closed decision; the caller prints
    the totals. Before the first write, a decision with no generated body or no Parent line prints a skip line, and
    the step writes none of its findings; the others go on. A renamed finding whose decision is not approved stays
    filed with no line. A refresh keeps the parent that the decision names. A dry run prints the same lines and
    writes nothing. The step refuses when the synced tip moves after its reading.
    """
    ledger = writer.ledger
    findings = tuple(findings)
    ids = tuple(finding.finding_id for finding in findings)
    filed = frozenset(filed_decisions(findings))
    del findings
    approved = approval_check(filed)
    with ledger.follow_outcomes():
        planned = ledger.declaration_reading(ids, approved)
    skipped: list[Path] = []
    actions = _follow_plan(planned)
    proposals = ProposalReader(actions.inspect)
    for issue in actions.inspect:
        if not open_decision(issue, proposals):
            continue
        try:
            require_refreshable(proposals.read(issue))
        except (style_ledger.LedgerError, Refusal) as error:
            skipped.append(issue)
            print(skip_line(issue, error))
            # The source proof cannot refresh a decision without its generated body. Keep the
            # changed-file wait visible for these findings, rather than silently losing that work.
            waiting: Counter[tuple[str, str]] = Counter()
            for outcome in planned.outcomes:
                if (isinstance(outcome, style_ledger.FindingSite)
                        and isinstance(outcome.finding.state, style_ledger.Filed)
                        and outcome.finding.state.proposal == issue):
                    finding = outcome.finding
                    waiting[(finding.path, "changed since it was judged; source follow could not refresh the decision")] += 1
            print_finding_waits(issue, waiting)
    refused = {outcome.finding.finding_id for outcome in planned.outcomes
               if isinstance(outcome.finding.state, style_ledger.Filed) and outcome.finding.state.proposal in skipped}
    # Built means approved and in the code, so follow_declarations gets a new answer before it builds a rename.
    # The first step after the approval builds it.
    reading = (style_ledger.DeclarationReading(planned.tip, tuple(outcome for outcome in planned.outcomes
                                                                 if outcome.finding.finding_id not in refused))
               if refused else planned)
    if not dry_run and actions.writes - refused:
        with ledger.follow_outcomes():
            reading = ledger.follow_declarations((finding_id for finding_id in ids if finding_id not in refused),
                                                 reading.tip, approved, reading=reading)
    for outcome in reading.outcomes:
        if not isinstance(outcome, (style_ledger.DeclarationNotRead, style_ledger.DeclarationInPlace,
                                    style_ledger.RenameAwaitingApproval)):
            print(follow_line(outcome, reading.tip))
    removed = (_follow_plan(reading) if reading is not planned and not dry_run else actions).removed
    if style_config.ticket_source() is style_config.ReaderSource.RUST:
        pending = {key: {"issue": str(path), "reason": {"kind": "declaration_gone", "value": reading.tip}}
                   for key, path in removed.items() if key not in refused}
        plan = _withdrawal_plan(ledger, pending)
    else:
        plan = plan_withdrawal(ledger, {key: (path, style_ledger.DeclarationGone(reading.tip))
                                        for key, path in removed.items() if key not in refused})
    closes: list[Path] = []
    for close in plan.closes:
        print(f"close {close.issue}: {close.reason}")
        if dry_run:
            closes.append(close.issue)
            continue
        try:
            proposal_command("close", str(close.issue), "--reason", close.reason)
            closes.append(close.issue)
        except (style_ledger.LedgerError, Refusal) as error:
            skipped.append(close.issue)
            print(skip_line(close.issue, error))
    if not dry_run:
        # Each decision that holds a followed finding refreshes, not only the ones this run moved, so a run that
        # stopped before its refresh ends on a rerun. A refresh writes only when the decision's bytes change.
        followed = {finding.state.proposal for finding in ledger.held_findings(style_ledger.HeldFindingsInState("filed"))
                    if isinstance(finding.state, style_ledger.Filed) and isinstance(finding.follow, style_ledger.FollowedDeclaration)}
        proposals = ProposalReader({*plan.refreshes, *followed})
        for issue in sorted((set(plan.refreshes) | {issue for issue in followed if open_decision(issue, proposals)})
                            - {close.issue for close in plan.closes} - set(skipped)):
            try:
                # The step prints only its own lines, as a dry run does; the notices of the refresh go to stderr.
                with redirect_stdout(sys.stderr):
                    decision = proposals.read(issue)
                    replace(writer, parent=decision_parent(decision)).refresh(decision)
            except (style_ledger.LedgerError, Refusal) as error:
                skipped.append(issue)
                print(skip_line(issue, error))
        if closes:
            renumber()
    return FollowRun(reading, tuple(closes), tuple(skipped))


def main(argv: list[str]) -> int:
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    filing = sub.add_parser("file")
    _ = filing.add_argument("--proposals", type=Path, required=True)
    _ = filing.add_argument("--parent", required=True)
    ranking = sub.add_parser("rank")
    _ = ranking.add_argument("--proposals", type=Path, required=True)
    linking = sub.add_parser("link-rules")
    _ = linking.add_argument("--proposals", type=Path, required=True)
    _ = sub.add_parser("complete")
    _ = sub.add_parser("candidates")
    showing = sub.add_parser("sites")
    _ = showing.add_argument("--issue", type=Path, required=True)
    reopening = sub.add_parser("reopen")
    targets = reopening.add_mutually_exclusive_group(required=True)
    _ = targets.add_argument("--issue", type=Path)
    _ = targets.add_argument("--all", action="store_true")
    _ = reopening.add_argument("--parent", default="")
    _ = reopening.add_argument("--dry-run", action="store_true")
    # A person who read the code files these built findings again, or keeps them built, without the applied check.
    _ = reopening.add_argument("--finding", action="append", default=[])
    _ = reopening.add_argument("--applied", action="append", default=[])
    _ = reopening.add_argument("--by", default="")
    following = sub.add_parser("follow")
    _ = following.add_argument("--proposals", type=Path, required=True)
    _ = following.add_argument("--dry-run", action="store_true")
    withdrawing = sub.add_parser("withdraw")
    _ = withdrawing.add_argument("--proposals", type=Path, required=True)
    _ = withdrawing.add_argument("--dry-run", action="store_true")
    migration = sub.add_parser("migrate")
    _ = migration.add_argument("--proposals", type=Path, required=True)
    _ = migration.add_argument("--parent", required=True)
    _ = migration.add_argument("--dry-run", action="store_true")
    deduplicating = sub.add_parser("drop-duplicates")
    _ = deduplicating.add_argument("--dry-run", action="store_true")
    dropping = sub.add_parser("drop-candidate")
    _ = dropping.add_argument("--idea", required=True)
    declining = sub.add_parser("decline")
    _ = declining.add_argument("--issue", type=Path, required=True)
    _ = declining.add_argument("--words", required=True)
    unwaiving = sub.add_parser("unwaive")
    _ = unwaiving.add_argument("--proposals", type=Path, required=True)
    _ = unwaiving.add_argument("--id", dest="ids", action="append", required=True)
    _ = unwaiving.add_argument("--by", required=True)
    for command in sub.choices.values():
        _ = command.add_argument("--repo", type=Path, default=Path.cwd())
    args = cast(ProposalArguments, parser.parse_args(argv))
    if args.command == "reopen" and not args.all and not args.parent:
        parser.error("reopen --issue requires --parent")
    read = args.command == "reopen" and bool(args.finding or args.applied)
    if read and args.all:
        parser.error("reopen --finding and --applied require --issue, not --all")
    if args.command == "reopen" and read != bool(args.by.strip()):
        parser.error("reopen --finding and --applied require --by, and --by requires one of them")
    if read and any(not name.strip() for name in (*args.finding, *args.applied)):
        parser.error("reopen --finding and --applied require a finding id")
    if args.command == "unwaive" and any(not name.strip() for name in args.ids):
        parser.error("unwaive --id requires a finding id")
    if args.command == "unwaive" and not args.by.strip():
        parser.error("unwaive --by requires a name")
    if args.command in ("file", "migrate", "reopen", "withdraw", "follow"):
        style_ledger.load_action_modules("style.add_style", "style.coverage_report", "direct.phase_reservation",
                                         "berth.work_name", "lib.scratch")
    if args.command == "file" or (args.command in ("migrate", "reopen") and not args.dry_run):
        style_ledger.load_action_modules("review_links.decision_items", "review_links.list_page")
    if args.command == "complete":
        style_ledger.load_action_modules("prioritize.renumber")
    if args.command in ("file", "migrate", "reopen", "withdraw", "follow", "complete"):
        style_ledger.load_decision_modules()
    times = FilingTimes(started) if args.command == "file" else None
    try:
        source = (style_ledger.preview_ledger(args.repo) if args.command in ("migrate", "reopen", "withdraw", "follow", "drop-duplicates")
                  and args.dry_run
                  else style_ledger.open_ledger(args.repo))
        with source as ledger:
            if times is not None:
                proposals = args.proposals.expanduser().resolve()
                result = file_proposals(ledger, proposals, args.parent, times=times)
                if result.skipped:
                    print(f"style_proposals: skipped {len(result.skipped)} decisions", file=sys.stderr)
                    return 1
            elif args.command == "rank":
                rank_proposals(ledger, args.proposals.expanduser().resolve())
            elif args.command == "link-rules":
                link_rules(ledger, args.proposals.expanduser().resolve())
            elif args.command == "decline":
                decline(ledger, args.issue.expanduser().resolve(), args.words)
            elif args.command == "unwaive":
                unwaive(ledger, args.proposals.expanduser().resolve(), tuple(args.ids), style_ledger.WaiveUndoneBy(args.by.strip()))
            elif args.command == "sites":
                sites(ledger, args.issue.expanduser().resolve())
            elif args.command == "candidates":
                candidates(ledger)
            elif args.command == "drop-candidate":
                drop_candidate(ledger, args.idea)
            elif args.command == "migrate":
                migrate(ledger, args.proposals.expanduser().resolve(), args.parent, dry_run=args.dry_run)
            elif args.command == "withdraw":
                # Each refresh keeps the parent its decision names, so the writer takes none.
                skipped = run_withdrawal(decision_writer(ledger, args.proposals.expanduser().resolve(), ""), dry_run=args.dry_run)
                if skipped:
                    print(f"style_proposals: skipped {len(skipped)} decisions", file=sys.stderr)
                    return 1
            elif args.command == "follow":
                writer = decision_writer(ledger, args.proposals.expanduser().resolve(), "")
                follow = run_follow(writer, unfiled_and_filed(ledger), dry_run=args.dry_run)
                print(follow_totals(follow))
                left = follow.count(style_ledger.DeclarationLeft) + follow.sites(style_ledger.NeedsJudgment)
                if follow.skipped:
                    print(f"style_proposals: skipped {len(follow.skipped)} decisions", file=sys.stderr)
                if left:
                    print(f"style_proposals: left {left} findings for a person", file=sys.stderr)
                if follow.skipped or left:
                    return 1
            elif args.command == "drop-duplicates":
                skipped = drop_duplicates(ledger, dry_run=args.dry_run)
                if skipped:
                    print(f"style_proposals: skipped {len(skipped)} decisions", file=sys.stderr)
                    return 1
            elif args.command == "reopen" and args.all:
                sweep = reopen_all(ledger, args.parent, dry_run=args.dry_run)
                if sweep.skipped:
                    print(f"style_proposals: skipped {len(sweep.skipped)} issues", file=sys.stderr)
                if sweep.unchecked_renames:
                    print(f"style_proposals: cannot check {sweep.unchecked_renames} built findings", file=sys.stderr)
                if sweep.skipped or sweep.unchecked_renames:
                    return 1
            elif args.command == "reopen":
                reading = PersonRead(args.by.strip(), tuple(args.finding), tuple(args.applied)) if read else CHECK_ONLY
                unchecked_renames = reopen(ledger, args.issue.expanduser().resolve(), args.parent, reading=reading,
                                           dry_run=args.dry_run)
                if unchecked_renames:
                    print(f"style_proposals: cannot check {len(unchecked_renames)} built findings", file=sys.stderr)
                    return 1
            else:
                complete(ledger)
        return 0
    except style_ledger.LedgerError as error:
        print(f"style_proposals: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as error:
        print(f"style_proposals: {error}", file=sys.stderr)
        return 2
    finally:
        if times is not None:
            print(times.line(), file=sys.stderr)


class ProposalArguments(argparse.Namespace):
    command: str = ""
    repo: Path = Path()
    proposals: Path = Path()
    parent: str = ""
    issue: Path = Path()
    words: str = ""
    idea: str = ""
    dry_run: bool = False
    all: bool = False
    finding: list[str] = []
    applied: list[str] = []
    by: str = ""
    ids: list[str] = []


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
