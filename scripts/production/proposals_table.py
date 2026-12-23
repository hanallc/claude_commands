#!/usr/bin/env python3
"""Print every proposal still open for the user as one Markdown table.

Usage: proposals_table.py [--production <production name>] [--next]

Without `--production`, the doc is the one held by the update timer of the calling session
(`CLAUDE_CODE_SESSION_ID`). Three sources, in this order:

  1. issues: each `*.md` directly in the issues folder the production doc's `Proposals` line
     names, while its frontmatter's status is open and its tags hold `proposal`;
  2. the plan backlog: ledger lines ending `proposed` or `deferred`;
  3. add-ons: the entries each unit's runs hold until the showrunner says build, save for later
     or drop.

Each row says what the change is and what the user can do about it, or for an add-on who decides
it. The rows waiting for the user's review come first, in urgency.py's order: an issue's level is
its optional `review_urgency` (`review_due` with soon, `review_marked` with user), its value the
score of its proposed stars, its prerequisite the first of its `depends_on`. The table reads only.
`--next` prints the one proposal /next shows and pins it until it leaves the waiting rows.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Callable
import json
import math
import os
import re
import sys
from dataclasses import replace
from datetime import date, datetime
from itertools import islice
from pathlib import Path
from typing import NamedTuple, cast


from scripts.lib import conf
from scripts.production import record_store, showrunners, staff
from scripts.production.production_doc import Refusal
from scripts.production.issues import ALL_FIELDS, Issue
from scripts.production.proposal_issue import AwaitingApproval, InProgress, ProposalProgress, proposal_progress, proposal_proposer, staff_name
from scripts.production.proposals_folder import ledger, owners, proposal_issues, scope_docs

from scripts.direct import plan_history

from scripts.lib import unit_runs
from scripts.lib import urgency
from scripts.lib.user_zone import user_zone

from scripts.prioritize import renumber

# A backlog line's key: this, its ledger's path, then its title.
BACKLOG_KEY = "backlog: "
# A run keeps its pending add-ons in a directory named by its run id, under any run root.
PENDING_NAME = "next_items_pending.md"
# The Production Context line that names the issues folder a production files its proposals in.
# A state says what the user can do, in their terms.
REVIEW_STATE = "waiting for your review"
IN_PROGRESS_STATE = "in progress"
# An add-on is the showrunner's to settle, not the user's (user, 2026-10-12).
ADD_ON_STATE = "the showrunner decides: build, save for later, or drop"
BACKLOG_STATES = {"proposed": REVIEW_STATE, "deferred": "deferred until you ask for it"}
UNTITLED_ADD_ON = "an add-on with no description"
NONE = "—"

BACKLOG_LINE = re.compile(r"^- (?P<date>\d{4}-\d{2}-\d{2}) (?P<title>.+) — (?P<state>proposed|deferred)\s*$")
# The file a backlog line names, as `(file.md)` or `([[file]])`, closes its title.
BACKLOG_FILE = re.compile(r"\s*\((?:\[\[(?P<link>[^\]]+)\]\]|(?P<file>[^()]+\.md))\)$")
BY_LINE = re.compile(r"(?:Proposed|Written) (?P<date>\d{4}-\d{2}-\d{2}) by (?P<who>[^.,(]+)")
# A pending add-on is one top-level list item with its fields on the lines below it. Units
# write its title in three ways: on a `Title:` line, as the item's bold lead, or after the
# action word. The action word alone is never a title.
ADD_ON_ENTRY = re.compile(r"^- (?P<text>.+)$")
ADD_ON_FIELD = re.compile(r"^\s+(?:- )?(?P<name>[A-Z][A-Za-z ]*):\s*(?P<value>.+)$")
ADD_ON_BOLD = re.compile(r"^\*\*(?P<lead>.+?)\*\*(?P<rest>.*)$")
ADD_ON_ACTION = re.compile(r"^(?:add|change|remove)\s*[·:]\s*", re.IGNORECASE)
ACTION_WORDS = frozenset({"add", "change", "remove"})
# Where an entry with no title finds its words, in this order.
DESCRIBING_FIELDS = ("proposed", "need", "why needed", "why")
SENTENCE_END = re.compile(r"(?<=[.!?])\s")
# The stars a proposal's writer proposes, on its `Proposed ranking:` line until the user confirms them.
RANKING_LINE = re.compile(r"^Proposed ranking:(?P<values>.*)$", re.MULTILINE)
RANKING_GOAL = re.compile(r"\bgoal (?P<ordinal>\d+) - ")
STAR_FIELDS = ("alignment", "impact", "urgency", "effort")
UNSCORED = -math.inf


class Row(NamedTuple):
    proposer: str
    proposal: str
    date: str
    state: str


IMPROVEMENT_INDEX = 'proposed-improvement-rows-v1'


def proposed_improvement(line: str) -> Row | None:
    match = BACKLOG_LINE.fullmatch(line)
    if match is None or match['state'] != 'proposed':
        return None
    return Row('plan backlog', BACKLOG_FILE.sub('', match['title']), match['date'], REVIEW_STATE)


def proposed_improvements(path: Path, revision: record_store.FileStamp) -> tuple[Row, ...]:
    """Check ledger access and return the proposed rows for its revision."""
    with path.open('rb', buffering=0) as ledger:
        if record_store.stat_stamp(os.fstat(ledger.fileno())) != revision:
            raise record_store.ReviewSourceRevisionChanged(str(path))
        rows = _indexed_proposed_improvements(path, revision)
    if record_store.file_stamp(path) != revision:
        raise record_store.ReviewSourceRevisionChanged(str(path))
    return rows


@record_store.newest_revision
def _indexed_proposed_improvements(path: Path, revision: record_store.FileStamp) -> tuple[Row, ...]:
    saved = record_store.load_review_source_index(path, IMPROVEMENT_INDEX, revision)
    if not isinstance(saved, record_store.ReviewSourceIndex):
        rows: list[Row] = []
        for row in saved:
            if not isinstance(row, list) or len(cast(list[object], row)) != 2:
                break
            title, day = cast(list[object], row)
            if not isinstance(title, str) or not isinstance(day, str):
                break
            rows.append(Row('plan backlog', title, day, REVIEW_STATE))
        else:
            return tuple(rows)
    with path.open(encoding='utf-8') as stream:
        rows = [row for chunk in stream for line in chunk.splitlines() if (row := proposed_improvement(line)) is not None]
        if (record_store.stat_stamp(os.fstat(stream.fileno())) != revision
                or record_store.file_stamp(path) != revision):
            raise record_store.ReviewSourceRevisionChanged(str(path))
    record_store.save_review_source_index(path, IMPROVEMENT_INDEX, revision, ((row.proposal, row.date) for row in rows))
    return tuple(rows)


def read_lines(path: Path, *, sources: list[Path] | None = None) -> list[str]:
    """Read lines. A source collector retains paths and requires readable existing files."""
    if sources is not None:
        sources.append(path)
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError):
        if sources is not None:
            raise
        return []


def proposer_lines(path: Path, sources: list[Path] | None) -> list[str]:
    """Read only the lines that can name the proposer."""
    if sources is not None:
        sources.append(path)
    try:
        with path.open('rb') as source:
            return [line.decode('utf-8').rstrip('\r\n') for line in islice(source, 12)]
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError):
        if sources is not None:
            raise
        return []


def by_line(lines: list[str]) -> tuple[str, str]:
    """The proposer and date a doc states as `Proposed|Written <date> by <who>`, or two empty strings."""
    found = BY_LINE.search(" ".join(lines))
    return (found["who"].strip(), found["date"]) if found else ("", "")


def backlog_rows(backlog: Path) -> list[Row]:
    """The rows of the plan backlog folder's ledger.md."""
    return ledger_rows(backlog / "ledger.md")


def ledger_rows(ledger: Path, *, sources: list[Path] | None = None) -> list[Row]:
    """The rows of one improvement ledger; a file a line names is beside the ledger."""
    backlog = ledger.parent
    rows: list[Row] = []
    for line in read_lines(ledger, sources=sources):
        found = BACKLOG_LINE.match(line)
        if found is None:
            continue
        title = found["title"]
        named = BACKLOG_FILE.search(title)
        proposer = ""
        if named is not None:
            title = title[: named.start()]
            file_name = named["file"] or f"{named['link']}.md"
            proposer, _ = by_line(proposer_lines(backlog / file_name, sources))
        rows.append(Row(proposer or "plan backlog", title, found["date"], BACKLOG_STATES[found["state"]]))
    return rows


def issue_state(issue: Issue, progress: ProposalProgress) -> str:
    """In progress by its unit once approved or started, else the user's to review."""
    match progress:
        case AwaitingApproval():
            return REVIEW_STATE
        case InProgress():
            unit = staff_name(issue.value("unit")) if issue.value("unit") else ""
            return f"{IN_PROGRESS_STATE} by {unit}" if unit else IN_PROGRESS_STATE


class IssueRow(NamedTuple):
    """A proposal issue's row, the progress it was built from, and what orders it while it waits."""
    progress: ProposalProgress
    entry: urgency.Entry[Row]

    def order(self) -> tuple[str, str]:
        """Oldest first."""
        return self.entry.item.date, self.entry.item.proposal


def stars(text: str) -> int:
    return text.count(renumber.STAR)


def proposal_score(issue: Issue, *, sources: list[Path] | None = None) -> float:
    """The score the vault's ranking gives the issue's stars, from its frontmatter once confirmed, else
    from its `Proposed ranking:` line; UNSCORED when either lacks a value.

    The goal's bonus counts down from the first goal, so it differs from the vault's by one amount
    for every proposal and keeps their order.
    """
    goal_text = issue.value("backlog_goal")
    values = {name: stars(issue.value(f"backlog_{name}")) for name in STAR_FIELDS}
    if not goal_text or not all(values.values()):
        body = issue.value("body") if "body" in issue.fields else read_body(issue.path, sources=sources)
        line = RANKING_LINE.search(body)
        parts = {part.strip().split(" ", 1)[0]: part.strip() for part in (line["values"] if line else "").split("·")}
        goal_text = parts.get("goal", "").removeprefix("goal ")
        values = {name: stars(parts.get(name, "")) for name in STAR_FIELDS}
    ordinal = re.match(r"(\d+) - ", goal_text)
    if ordinal is None or not all(1 <= count <= len(renumber.URGENCY_BONUSES) for count in values.values()):
        return UNSCORED
    goal = renumber.Goal(value=goal_text, ordinal=int(ordinal[1]), bonus=-2 * int(ordinal[1]))
    return renumber.calculate_score(goal, {f"backlog_{name}": count for name, count in values.items()})


def read_body(path: Path, *, sources: list[Path] | None = None) -> str:
    text = "\n".join(read_lines(path, sources=sources))
    parts = text.split("\n---", 2) if text.startswith("---") else ["", "", text]
    return parts[-1]


def day(text: str, *, sources: list[Path] | None = None) -> datetime | None:
    if text in ("", NONE):
        return None
    try:
        moment = date.fromisoformat(text)
    except ValueError:
        if sources is not None:
            raise
        return None
    return datetime(moment.year, moment.month, moment.day)


def issue_urgency(issue: Issue, *, sources: list[Path] | None = None) -> urgency.Urgency:
    """Read review urgency. A collector rejects invalid values; other callers use normal urgency."""
    try:
        return urgency.from_fields({key: issue.value(f"review_{key}") for key in ("urgency", "due", "marked")})
    except urgency.UrgencyError as error:
        if sources is not None:
            raise ValueError(f"{issue.path}: {error}") from error
        print(f"proposals_table: {issue.path.name}: {error}; read as normal", file=sys.stderr)
        return urgency.Urgency()


def issue_row(issue: Issue, record: staff.StaffSnapshot, *, sources: list[Path] | None = None) -> IssueRow:
    """Use the issue file name as the proposal title."""
    progress = proposal_progress(issue)
    level = issue_urgency(issue, sources=sources) if isinstance(progress, AwaitingApproval) else urgency.Urgency()
    shown = urgency.cell(level)
    proposer = proposal_proposer(issue, record)
    row = Row(staff_name(proposer, record) if proposer else NONE, issue.path.stem,
              issue.value("date_created") or NONE,
              issue_state(issue, progress) + (f" · {shown}" if shown else ""))
    waits = isinstance(progress, AwaitingApproval)
    entry = urgency.Entry(str(issue.path), row, level, day(row.date, sources=sources),
                          (proposal_score(issue, sources=sources) if waits else UNSCORED,),
                          next(iter(issue.fields.get("depends_on", [])), ""))
    return IssueRow(progress, entry)


def issue_entries(found: list[Issue], *, sources: list[Path] | None = None,
                  record: staff.StaffSnapshot | None = None) -> tuple[list[urgency.Entry[Row]], list[Row]]:
    """The waiting issues, to be ordered, and the rows of the ones in progress, oldest first."""
    rows: list[IssueRow] = []
    if found:
        # One staff read serves every row.
        members = staff.snapshot() if record is None else record
        rows = sorted((issue_row(issue, members, sources=sources) for issue in found), key=IssueRow.order)
    folder = {issue.path.stem: str(issue.path) for issue in found}
    # `depends_on` names an issue by its file name; an entry's prerequisite is its key, the path.
    waiting = [replace(row.entry, after=folder.get(row.entry.after, ""))
               for row in rows if isinstance(row.progress, AwaitingApproval)]
    return waiting, [row.entry.item for row in rows if isinstance(row.progress, InProgress)]


def issue_rows(found: list[Issue]) -> list[Row]:
    """One row per open proposal issue: the waiting ones in urgency.py's order, then the ones in progress."""
    waiting, in_progress = issue_entries(found)
    return [entry.item for entry in urgency.order(waiting)] + in_progress


def file_date(path: Path) -> str:
    try:
        return f"{datetime.fromtimestamp(path.stat().st_mtime, user_zone()):%Y-%m-%d}"
    except OSError:
        return NONE


def head_title(text: str) -> str:
    """The title an entry's first line holds, or nothing when that line is only its action."""
    bold = ADD_ON_BOLD.match(text)
    if bold is not None:
        lead = bold["lead"].strip()
        text = bold["rest"].lstrip(" —–-:·") if lead.lower() in ACTION_WORDS else lead
    if text.startswith("Action:"):
        return ""
    title = ADD_ON_ACTION.sub("", text.strip()).split(" · ")[0].strip()
    return "" if title.lower() in ACTION_WORDS else title


def add_on_titles(lines: list[str]) -> list[str]:
    """What each entry of a pending add-on list is, in the list's order: its title, else the
    first sentence of the field that describes it."""
    starts = [index for index, line in enumerate(lines) if ADD_ON_ENTRY.match(line)]
    titles: list[str] = []
    for start, end in zip(starts, [*starts[1:], len(lines)]):
        fields = {found["name"].strip().lower(): found["value"].strip()
                  for line in lines[start + 1:end] if (found := ADD_ON_FIELD.match(line))}
        described = next((SENTENCE_END.split(fields[name], maxsplit=1)[0].rstrip(".")
                          for name in DESCRIBING_FIELDS if name in fields), "")
        titles.append(fields.get("title") or head_title(lines[start][2:].strip()) or described or UNTITLED_ADD_ON)
    return titles


def add_on_rows(unit: str, pending: Path) -> list[Row]:
    """One row per entry of a run's pending add-on list; its date is the list's last change."""
    date = file_date(pending)
    return [Row(unit, title, date, ADD_ON_STATE) for title in add_on_titles(read_lines(pending))]


def unit_plans(plan: Path) -> list[Path]:
    """The paths a unit's runs may have recorded its plan under: where it is now, and `docs/plans`
    when the finished plan has moved to `docs/as-built`."""
    if plan.parent.name == "as-built":
        return [plan, plan.parent.parent / "plans" / plan.name]
    return [plan]


def unit_add_on_rows(unit: str, plan: Path) -> list[Row]:
    rows: list[Row] = []
    for path in unit_plans(plan):
        for run in plan_history.plan_runs(path):
            rows.extend(row for root in unit_runs.run_roots() for row in add_on_rows(unit, root / run.stem / PENDING_NAME))
    rows.extend(row for folder in unit_runs.unit_folders() if folder.parent.name == unit
                for row in add_on_rows(unit, folder / PENDING_NAME))
    return rows


def unit_plan_paths(records: dict[str, object]) -> dict[str, Path]:
    plans: dict[str, Path] = {}
    for unit, record in records.items():
        plan = cast(dict[str, object], record).get("plan") if isinstance(record, dict) else None
        if isinstance(plan, str):
            plans[unit] = Path(plan)
    return plans


def worktree_of(plan: Path) -> Path:
    """A plan lives at `<worktree>/docs/<plans|as-built>/<name>.md`."""
    return plan.parent.parent.parent


def escaped(cell: str, width: int) -> str:
    text = " ".join(cell.split()).replace("|", "\\|")
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def table(rows: list[Row]) -> str:
    settings = conf.read("proposals_table")
    title_width, state_width = settings.whole("title_width"), settings.whole("state_width")
    lines = ["| Proposed by | Proposal | Date | State |", "| --- | --- | --- | --- |"]
    for row in rows:
        cells = (escaped(row.proposer, title_width), escaped(row.proposal, title_width), row.date,
                 escaped(row.state, state_width))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def queue(doc: Path, *, record: staff.StaffSnapshot | None = None) -> str:
    """The name urgency.py pins the proposal /next showed under."""
    from scripts.production.store_owner import document_id

    return f"proposal-{document_id(doc, record=record)}"


def scope_issues(doc: Path, below: bool = False, *, sources: list[Path] | None = None,
                 select: Callable[[Issue], bool] | None = None, keys: frozenset[str] = ALL_FIELDS,
                 record: staff.StaffSnapshot | None = None) -> list[Issue]:
    """The open proposal issues of the production, and with `below` of each one below it, from each one's folder."""
    found: dict[Path, Issue] = {}
    for each in scope_docs(doc, below, record=record):
        for issue in proposal_issues(each, sources=sources, select=select, keys=keys, record=record):
            _ = found.setdefault(issue.path, issue)
    if not found:
        return []
    record = staff.snapshot() if record is None else record
    names = owners(doc, below, record=record)
    return [issue for issue in found.values() if proposal_proposer(issue, record) in names]


def improvement_ledgers(doc: Path, below: bool = False) -> list[Path]:
    """The Improvement queue ledger of the production, and with `below` of each one below it, once each."""
    paths: dict[Path, None] = {}
    for each in scope_docs(doc, below):
        found = ledger(each)
        if found is not None:
            paths[found] = None
    return list(paths)


def waiting_entries(doc: Path, below: bool = False, *, sources: list[Path] | None = None,
                    issues: list[Issue] | None = None,
                    record: staff.StaffSnapshot | None = None) -> tuple[list[urgency.Entry[Row]], list[Row]]:
    """The proposals waiting for the user's review, to be ordered, then the other issue and backlog rows.

    Only the production's own, and with `below` those of each production below it: issues their
    proposer field gives to one of them, and the lines of the Improvement queue ledgers their docs name.
    A caller that already holds the `scope_issues` result gives it as `issues`, so the folder is read once.
    """
    scoped = scope_issues(doc, below, sources=sources, record=record) if issues is None else issues
    waiting, in_progress = issue_entries(scoped, sources=sources, record=record)
    rest = list(in_progress)
    for found in improvement_ledgers(doc, below):
        for row in ledger_rows(found, sources=sources):
            if row.state == REVIEW_STATE:
                waiting.append(urgency.Entry(f"{BACKLOG_KEY}{found}: {row.proposal}", row,
                                             since=day(row.date, sources=sources),
                                             value=(UNSCORED,)))
            else:
                rest.append(row)
    return waiting, rest


def open_rows(doc: Path, records: dict[str, object]) -> list[Row]:
    """The waiting proposals, the one /next shows first; then the rest; then the add-ons."""
    waiting, rows = waiting_entries(doc)
    rows = [entry.item for entry in urgency.queue_order(waiting, queue(doc))] + rows
    for unit, plan in unit_plan_paths(records).items():
        rows.extend(unit_add_on_rows(unit, plan))
    return rows


def proposal_text(shown: urgency.Entry[Row]) -> str:
    """A waiting proposal as /next prints it: its title, then the file to read."""
    where = Path(shown.key.removeprefix(BACKLOG_KEY).split(": ", 1)[0])
    return f"{shown.item.proposal}\n{where}"


def next_proposal(doc: Path) -> str:
    """The proposal /next shows, and the file to read: the one shown last while it waits, else the first."""
    waiting, _ = waiting_entries(doc)
    shown = urgency.top(waiting, queue(doc))
    return proposal_text(shown) if shown is not None else "no proposal is waiting for your review"


def main(arguments: list[str]) -> int:
    from scripts.direct import phase_table

    one = "--next" in arguments
    match [argument for argument in arguments if argument != "--next"]:
        case ["--production", name]:
            row = showrunners.owner_for(name)
            if isinstance(row.doc, staff.DocUnfilled): raise Refusal(f"{row.name}: no production document")
            doc: Path | None = row.doc.path
        case []:
            doc = showrunners.production_of(os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
            if doc is None:
                print("proposals_table: this session is no production's showrunner; pass --production <name>",
                      file=sys.stderr)
                return 1
        case _:
            print("usage: proposals_table.py [--production <production name>] [--next]", file=sys.stderr)
            return 2
    if one:
        print(next_proposal(doc.expanduser().resolve()))
        return 0
    try:
        records = cast(dict[str, object], json.loads(phase_table.show_production(doc)))
    except (OSError, ValueError, Refusal) as error:
        print(f"proposals_table: {error}", file=sys.stderr)
        return 1
    rows = open_rows(doc.expanduser().resolve(), records)
    print(table(rows) if rows else "no open proposals")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
