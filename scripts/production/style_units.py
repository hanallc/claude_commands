#!/usr/bin/env python3
"""Read style ledgers and run records for the showrunner's ticket table."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sqlite3
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import NamedTuple, cast

from scripts.production import live_units
from scripts.style import rules, style_config
from scripts.style import style_ledger, style_reader
from scripts.style.live_proposals import ProposalReader
from scripts.production import display_cells
from scripts.production import staff, session_staff, unit_lookup
from scripts.production.proposal_issue import ApprovedDecision, decision_answer
from scripts.direct import plan_history
from scripts.lib import conf
from scripts.lib.user_zone import user_zone

DECISION_FOLDER = Path()


class Ticket(NamedTuple):
    id: str
    unit: str
    kind: str
    rule: str
    crate: str
    files: str
    sites: str
    rules: str
    finding_ids: str
    state: str


class Refill(NamedTuple):
    at: str
    outcome: str


class NoTicket(NamedTuple):
    """The unit has no assigned or checkpointed ticket."""


class FamilyCounts(NamedTuple):
    built: int = 0
    left: int = 0
    recent: int = 0
    filed: int = 0


class FindingGroup(NamedTuple):
    proposal: str
    state: str
    build_ticket: str
    built_at: str
    findings: int


class DecisionFamily(NamedTuple):
    family: rules.Family | rules.NotStyleUnit
    approved: bool


class DecisionFileMissing(NamedTuple):
    """The decision file cannot be read; built findings can use their ticket."""


class TimeUnavailable(NamedTuple):
    """A stored value has no valid time with an offset."""


@dataclass
class LedgerSnapshot:
    tickets: dict[str, Ticket] = field(default_factory=dict)
    refills: dict[str, Refill] = field(default_factory=dict)
    counts: dict[str, FamilyCounts] = field(default_factory=dict)
    splits: dict[str, style_ledger.RecordedSplit] = field(default_factory=dict)
    total_filed: int = 0


def parsed_time(value: str) -> datetime | TimeUnavailable:
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return TimeUnavailable()
    return result if result.tzinfo is not None else TimeUnavailable()


def clock(value: str, zone: tzinfo) -> str:
    at = parsed_time(value)
    return at.astimezone(zone).strftime("%H:%M") if isinstance(at, datetime) else display_cells.NONE


def decision_family(path: Path, rule_families: Mapping[str, rules.Family],
                    proposals: ProposalReader | None = None) -> DecisionFamily | DecisionFileMissing:
    proposals = proposals or ProposalReader((path,))
    if not proposals.exists(path):
        return DecisionFileMissing()
    try:
        issue = proposals.read(path)
    except (OSError, UnicodeError):
        return DecisionFileMissing()
    family = rule_families.get(issue.value("style_rule_blob"), rules.NotStyleUnit())
    return DecisionFamily(family, isinstance(decision_answer(issue), ApprovedDecision))


def columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    rows = cast(list[tuple[int, str, str, int, object, int]],
                connection.execute(f"PRAGMA table_info({table_name})").fetchall())
    return {row[1] for row in rows}


def read_snapshot(database: Path, now: datetime, decision_folder: Path,
                  decisions: dict[Path, DecisionFamily | DecisionFileMissing]) -> LedgerSnapshot:
    """Open a database once, without a lock file, migration or write."""
    snapshot = LedgerSnapshot()
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.OperationalError:
        return snapshot
    with closing(connection):
        # Map read pages to avoid one system call for each ledger page.
        _ = connection.execute("PRAGMA mmap_size=536870912")
        if style_config.ticket_source() is style_config.ReaderSource.RUST:
            writer = style_reader.TicketWriter(connection)
            report = cast(dict[str, object], writer.write("decide-shared", ("unit_report",))["result"])
            tickets = cast(list[tuple[str, str, str, str, str, str, str, str, str, str]], report["tickets"])
            snapshot.tickets = {item[1]: Ticket(*item) for item in tickets}
            refills = cast(list[tuple[str, str, str]], report["refills"])
            snapshot.refills = {unit: Refill(at, outcome) for unit, at, outcome in refills}
            splits = cast(list[tuple[str, int, int, int, int, str]], report["splits"])
            snapshot.splits = {unit: style_ledger.RecordedSplit(ready, changed, structure, other, at)
                               for unit, ready, changed, structure, other, at in splits}
            if "findings" not in report:
                return snapshot
            ticket_families = dict(cast(list[tuple[str, str]], report["families"]))
            grouped = cast(list[tuple[str, str, str, str, int]], report["findings"])
        else:
            ticket_columns = columns(connection, "tickets")
            finding_columns = columns(connection, "held_findings")
            if ticket_columns:
                rows = cast(list[tuple[str, str, str, str, str, str, str, str, str, str]], connection.execute(
                    "SELECT id,unit,kind,rule,crate,files,sites,rules,finding_ids,state FROM tickets "
                    + "WHERE state IN ('assigned','checkpointed') ORDER BY created_at,id").fetchall())
                for row in rows:
                    ticket = Ticket(*row)
                    _ = snapshot.tickets.setdefault(ticket.unit, ticket)
            if columns(connection, "refill_results"):
                rows_refill = cast(list[tuple[str, str, str]], connection.execute(
                    "SELECT unit,at,outcome FROM refill_results").fetchall())
                snapshot.refills = {row[0]: Refill(row[1], row[2])
                                    for row in rows_refill if row[2]}
                rows_split = cast(list[tuple[str, int, int, int, int, str]], connection.execute(
                    "SELECT unit,ready,changed,structure,other,split_at FROM refill_results "
                    + "WHERE split_at != ''").fetchall())
                snapshot.splits = {
                    row[0]: style_ledger.RecordedSplit(row[1], row[2], row[3], row[4], row[5]) for row in rows_split
                }
            if not finding_columns:
                return snapshot
            built_at = "h.built_at" if "built_at" in finding_columns else "h.updated_at"
            if "built_at" not in finding_columns and ticket_columns and "build_ticket" in finding_columns:
                built_at = style_ledger.legacy_built_at_sql("h")
            build_ticket = "build_ticket" if "build_ticket" in finding_columns else "''"
            ticket_families = {}
            if ticket_columns:
                ticket_families = dict(cast(list[tuple[str, str]], connection.execute(
                    "SELECT id,family FROM tickets").fetchall()))
            grouped = cast(list[tuple[str, str, str, str, int]], connection.execute(
                f"SELECT h.proposal,h.state,{build_ticket},{built_at},count(*) FROM held_findings h "
                + f"WHERE h.state IN ('built','filed') GROUP BY h.proposal,h.state,{build_ticket},{built_at}"
            ).fetchall())
        pinned = cast(list[tuple[str, bytes]], connection.execute("SELECT blob,text FROM rule_texts").fetchall())
        rule_families: dict[str, rules.Family] = {
            blob: family for blob, text in pinned
            if isinstance(family := rules.pinned_family(text.decode(errors="replace")), str)
        }

        def decision_path(proposal: str) -> Path:
            return (decision_folder / Path(proposal).expanduser()).resolve()

        proposals = ProposalReader(path for row in grouped if (path := decision_path(FindingGroup(*row).proposal)) not in decisions)
        for row in grouped:
            finding = FindingGroup(*row)
            if finding.state == "filed":
                snapshot.total_filed += finding.findings
            path = decision_path(finding.proposal)
            if path not in decisions:
                decisions[path] = decision_family(path, rule_families, proposals)
            decision = decisions[path]
            if isinstance(decision, DecisionFamily):
                family = decision.family
                approved = decision.approved
            else:
                family = ticket_families.get(finding.build_ticket, "") if finding.state == "built" else rules.NotStyleUnit()
                approved = False
            if not isinstance(family, str) or not family:
                continue
            counts = snapshot.counts.get(family, FamilyCounts())
            at = parsed_time(finding.built_at)
            recent = finding.state == "built" and isinstance(at, datetime) and now - timedelta(days=1) <= at <= now
            snapshot.counts[family] = FamilyCounts(
                counts.built + (finding.findings if finding.state == "built" else 0),
                counts.left + (finding.findings if finding.state == "filed" and approved else 0),
                counts.recent + (finding.findings if recent else 0),
                counts.filed + (finding.findings if finding.state == "filed" else 0),
            )
    return snapshot


def json_items(value: str) -> list[object]:
    try:
        decoded = cast(object, json.loads(value))
    except json.JSONDecodeError:
        return []
    return cast(list[object], decoded) if isinstance(decoded, list) else []


def ticket_work(ticket: Ticket) -> str:
    if ticket.kind == "proposal":
        count, noun = len(json_items(ticket.finding_ids)), "finding"
    elif ticket.kind == "listed":
        count, noun = len(json_items(ticket.sites)), "site"
    else:
        count, noun = len(json_items(ticket.files)), "file"
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def ticket_cell(ticket: Ticket) -> str:
    rule = Path(ticket.rule).stem
    if not rule:
        stems = [Path(value).stem for value in json_items(ticket.rules) if isinstance(value, str)]
        rule = stems[0] + (f"+{len(stems) - 1}" if len(stems) > 1 else "") if stems else display_cells.NONE
    number = ticket.id.removeprefix(ticket.unit + "-")
    return f"#{number} · {rule} · {ticket.crate} · {ticket_work(ticket)}"


def record_fields(record: object) -> dict[str, object]:
    return cast(dict[str, object], record) if isinstance(record, dict) else {}


def newest_step(record: object) -> display_cells.OpenStep | display_cells.NoOpenStep:
    fields = record_fields(record)
    plan = fields.get("plan")
    runs = plan_history.plan_runs(Path(plan)) if isinstance(plan, str) else []
    return display_cells.open_step(display_cells.run_events(runs[-1])) if runs else display_cells.NoOpenStep()


def format_step(step: display_cells.OpenStep | display_cells.NoOpenStep,
                ticket: Ticket | NoTicket, idle: str) -> str:
    wording = {
        "impl": f"writing {ticket_work(ticket)}" if isinstance(ticket, Ticket) else "writing",
        "fix": "fixing review findings",
        "review": "reviewing",
        "test": "testing",
        "checkpoint sent": "waiting for the showrunner to merge",
    }
    if isinstance(step, display_cells.OpenStep):
        label, activity = step.label.strip(), step.text.strip()
        generic = {*wording, *wording.values(), "writing"}
        if activity and activity.casefold() not in generic:
            return activity
        return wording.get(label.casefold(), label or display_cells.NONE)
    if isinstance(ticket, Ticket):
        return wording["checkpoint sent"] if ticket.state == "checkpointed" else f"starting {ticket_work(ticket)}"
    return idle


def eta_cell(record: object, zone: tzinfo) -> str:
    eta = record_fields(record_fields(record_fields(record).get("current")).get("eta")).get("time")
    return clock(eta, zone) if isinstance(eta, str) else display_cells.NONE


def unit_steps(units: list[live_units.LiveUnit], records: dict[str, object]
               ) -> dict[str, display_cells.OpenStep | display_cells.NoOpenStep]:
    return {unit.unit: newest_step(records.get(unit.unit)) for unit in units}


def left_cell(approved: int, filed: int, split: style_ledger.RecordedSplit | style_ledger.NoSplitRecorded,
              now: datetime) -> str:
    """Show the last measured split and its whole-minute age."""
    text = f"{approved:,}" if approved == filed else f"{approved:,} approved of {filed:,} filed"
    if isinstance(split, style_ledger.NoSplitRecorded):
        return text
    at = parsed_time(split.measured_at)
    if isinstance(at, TimeUnavailable):
        return text
    minutes = max(0, int((now - at).total_seconds() // 60))
    age = f"{minutes} min" if minutes < 60 else (
        f"{minutes // 60} h" if minutes < 1440 else f"{minutes // 1440} d")
    return (f"{text}: ready {split.ready:,} · changed {split.changed:,} · "
            + f"structure {split.structure:,} · other {split.other:,} ({age})")


def table(units: list[live_units.LiveUnit], records: dict[str, object], *, doc: Path,
          ledger_paths: Mapping[str, Path],
          now: datetime | None = None, zone: tzinfo | None = None,
          decision_folder: Path = DECISION_FOLDER) -> str:
    """Render a snapshot; callers can supply fixed time and paths for tests."""
    now = now if now is not None else datetime.now(UTC)
    zone = zone if zone is not None else user_zone()
    paths = ledger_paths
    resolver = session_staff.RowResolver(staff.snapshot())
    holders = {row.name: row for row in unit_lookup.doc_units(doc, resolver.record)}
    config = style_config.read_config(doc)
    decisions: dict[Path, DecisionFamily | DecisionFileMissing] = {}
    snapshots: dict[Path, LedgerSnapshot] = {}
    with ThreadPoolExecutor(max_workers=1) as reads:
        steps = reads.submit(unit_steps, units, records)
        for path in paths.values():
            path = path.resolve()
            if path not in snapshots:
                snapshots[path] = read_snapshot(path, now, decision_folder, decisions)
        open_steps = steps.result()
    machines = display_cells.machine_column([unit.machine for unit in units])
    headers = ("Unit", "Status", *(("Machine",) if machines else ()), "Ticket", "Step", "ETA", "Findings built", "Last 24 h", "Findings left")
    table_rows: list[tuple[str, ...]] = []
    for index, unit in enumerate(units):
        snapshot = snapshots[paths[unit.unit].resolve()] if unit.unit in paths else LedgerSnapshot()
        owned = [snapshot.counts.get(family, FamilyCounts()) for family in config.assignment(unit.unit).families]
        counts = FamilyCounts(sum(item.built for item in owned), sum(item.left for item in owned),
                              sum(item.recent for item in owned), sum(item.filed for item in owned))
        holder = holders.get(unit.unit)
        if holder is None:
            session_staff.report_anomaly(f"{unit.unit}: staff ticket ownership is unavailable under {doc}")
        ticket = snapshot.tickets.get(str(holder.id), NoTicket()) if holder is not None else NoTicket()
        refill = snapshot.refills.get(unit.unit)
        idle = f"idle ({clock(refill.at, zone)})" if refill else "idle"
        idle_step = f"idle — {refill.outcome}" if refill else "idle"
        left = left_cell(counts.left, counts.filed, snapshot.splits.get(unit.unit, style_ledger.NoSplitRecorded()), now)
        cells = (holder.name if holder is not None else unit.unit, unit.status, *((machines[index],) if machines else ()), ticket_cell(ticket) if isinstance(ticket, Ticket) else idle,
                 format_step(open_steps[unit.unit], ticket, idle_step), eta_cell(records.get(unit.unit), zone),
                 f"{counts.built:,}", f"{counts.recent:,}", left)
        table_rows.append(cells)
    ticket_column = 3 if machines else 2
    headers, table_rows = display_cells.fitted(
        headers, table_rows, cuttable=(ticket_column + 1, ticket_column),
        columns=conf.read_or_repository("production").whole("units_table_columns"))
    number_headers = ("Findings built", "Last 24 h", "Findings left")
    lines = ["| " + " | ".join(display_cells.escaped(header) for header in headers) + " |",
             "| " + " | ".join("---:" if header in number_headers else "---" for header in headers) + " |"]
    lines.extend("| " + " | ".join(display_cells.escaped(cell) for cell in cells) + " |" for cells in table_rows)
    all_counts = [counts for snapshot in snapshots.values() for counts in snapshot.counts.values()]
    totals = FamilyCounts(sum(counts.built for counts in all_counts), sum(counts.left for counts in all_counts),
                          sum(counts.recent for counts in all_counts),
                          sum(snapshot.total_filed for snapshot in snapshots.values()))
    filed = f" of {totals.filed:,} filed" if totals.left != totals.filed else ""
    total = (f"All families: {totals.built:,} findings built · {totals.left:,} approved findings left{filed} · "
             + f"{totals.recent:,} built in the last 24 h · ")
    if totals.recent:
        finish = (now + timedelta(days=totals.left / totals.recent)).astimezone(zone).strftime("%Y-%m-%d")
        total += f"ETA at that rate {finish}"
    else:
        total += "no ETA: nothing built in 24 h"
    return "\n".join([*lines, "", total])
