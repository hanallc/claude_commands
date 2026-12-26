"""Read natedev's checkpoints and account history beside the shared log outcomes."""

from __future__ import annotations

import math
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from enum import Enum
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Literal, cast

from scripts.production import session_staff, staff
from scripts.production.production_doc import Refusal
from scripts.accounts.worker_names import journal_entry
from scripts.usage.rollouts import parse_timestamp
from scripts.whoami import run_out
from scripts.agents import remote


class AllStaffProductions(Enum):
    CURRENT = "all recorded production documents"


ProductionScope = Path | AllStaffProductions


@dataclass(frozen=True)
class ReportSources:
    baseline_readings: Path
    claude_repo: Path
    production_docs: ProductionScope


def git_text(repo: Path, *arguments: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def production_owners(production_docs: ProductionScope, record: staff.StaffSnapshot) -> Iterator[staff.StaffRow]:
    """Yield showrunners with a recorded document in the selected scope."""
    return (owner for owner in record.find(kind="showrunner")
            if isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc))
            and (isinstance(production_docs, AllStaffProductions)
                 or owner.doc.path.parent.resolve() == production_docs.resolve()))


def production_paths(owner: staff.StaffRow, *, resolver: session_staff.RowResolver | None = None) -> tuple[Path, ...]:
    """Read the worktrees for a showrunner with a recorded document."""
    paths: list[Path] = []
    if isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc)) and owner.doc.machine == remote.local_machine():
        try:
            paths.append(session_staff.showrunner_folder(owner.doc.path))
        except Refusal as error:
            print(f"outcomes: {error}", file=sys.stderr)
    try:
        resolver = resolver if resolver is not None else session_staff.RowResolver(staff.snapshot())
        rows = resolver.record.find(kind="unit", parent=owner.id)
    except staff.StaffUnreadable as error:
        print(f"outcomes: {owner.name}: {error}", file=sys.stderr)
        return tuple(paths)
    for row in rows:
        tree = resolver.unit_worktree(row)
        if isinstance(tree, staff.WorktreeUnfilled):
            print(f"outcomes: {row.name}: the worktree is not recorded", file=sys.stderr)
            continue
        if tree.machine != remote.local_machine():
            continue
        folder = tree.path
        worktrees = git_text(folder, "worktree", "list", "--porcelain")
        if worktrees:
            first = worktrees.splitlines()[0]
            if first.startswith("worktree "):
                main = Path(first.removeprefix("worktree "))
                if main not in paths:
                    paths.append(main)
        if folder not in paths:
            paths.append(folder)
    return tuple(paths)


def repositories(claude_repo: Path, production_docs: ProductionScope, *,
                 resolver: session_staff.RowResolver | None = None) -> tuple[Path, ...]:
    try:
        resolver = resolver if resolver is not None else session_staff.RowResolver(staff.snapshot())
    except staff.StaffUnreadable as error:
        print(f"outcomes: {error}", file=sys.stderr)
        resolver = session_staff.RowResolver(staff.StaffSnapshot(()))
    candidates = [claude_repo]
    candidates.extend(
        path
        for owner in production_owners(production_docs, resolver.record)
        for path in production_paths(owner, resolver=resolver)
    )
    unique: dict[str, Path] = {}
    for candidate in candidates:
        common_text = git_text(candidate, "rev-parse", "--git-common-dir")
        if common_text is None:
            continue
        raw = Path(common_text.strip())
        common = (raw if raw.is_absolute() else candidate / raw).resolve()
        _ = unique.setdefault(str(common), candidate)
    return tuple(unique.values())


def default_sources() -> ReportSources:
    home = Path.home()
    claude = home / ".claude"
    state = home / ".local" / "state" / "usage-model"
    baseline = state / "workers-baseline"
    previous = state / "seats-baseline"
    if not baseline.exists() and previous.exists():
        try:
            _ = previous.rename(baseline)
        except FileNotFoundError:
            if not baseline.is_dir():
                raise
    return ReportSources(
        baseline / "readings-2026-10-10.jsonl",
        claude,
        AllStaffProductions.CURRENT,
    )


@dataclass(frozen=True)
class CompleteSourceRead:
    pass


@dataclass(frozen=True)
class MissingSource:
    pass


@dataclass(frozen=True)
class UnreadableSource:
    pass


@dataclass(frozen=True)
class PartialSourceRead:
    pass


LocalReadState = CompleteSourceRead | MissingSource | UnreadableSource | PartialSourceRead
LocalSourceFamily = Literal["readings", "baseline_readings", "account_roles", "checkpoints"]


@dataclass(frozen=True)
class LocalSourceResult:
    family: LocalSourceFamily
    added: int
    state: LocalReadState


@dataclass(frozen=True)
class IncrementalLogReader:
    lines: Callable[[BinaryIO], Iterator[tuple[int, bytes]]]
    fields: Callable[[bytes], dict[str, object]]
    cursor: Callable[[sqlite3.Connection, str, str], int]
    save_cursor: Callable[[sqlite3.Connection, str, str, int], None]


@dataclass(frozen=True)
class LocalOutcomeSources:
    readings: Path
    baseline_readings: Path
    account_roles: Path
    claude_repo: Path
    production_docs: ProductionScope


@dataclass(frozen=True)
class AmountRead:
    value: float


@dataclass(frozen=True)
class AmountNotReported:
    pass


@dataclass(frozen=True)
class AmountUnreadable:
    pass


AccountAmount = AmountRead | AmountNotReported | AmountUnreadable


@dataclass(frozen=True)
class AccountReading:
    account: str
    at: datetime
    remaining: AccountAmount
    credits: AccountAmount


@dataclass(frozen=True)
class CheckpointPhaseNamed:
    plan_slug: str
    phase_id: str


@dataclass(frozen=True)
class CheckpointPhaseNotNamed:
    pass


CheckpointSubject = CheckpointPhaseNamed | CheckpointPhaseNotNamed


@dataclass(frozen=True)
class MappedCheckpoint:
    machine: str
    run_id: str
    phase_instance_id: str


@dataclass(frozen=True)
class UnmappedCheckpoint:
    pass


CheckpointMapping = MappedCheckpoint | UnmappedCheckpoint


def default_paths() -> LocalOutcomeSources:
    # Only the local process imports account configuration; no live account read is needed.
    from scripts.accounts import accounts

    sources = default_sources()
    return LocalOutcomeSources(run_out.READINGS_LOG, sources.baseline_readings, accounts.roles_history_file(),
                               sources.claude_repo, sources.production_docs)


def account_amount(value: object, *, remaining: bool) -> AccountAmount:
    if value is None:
        return AmountNotReported()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return AmountUnreadable()
    try:
        number = float(value)
    except OverflowError:
        return AmountUnreadable()
    if not math.isfinite(number) or number < 0 or remaining and number > 100:
        return AmountUnreadable()
    return AmountRead(number)


def amount_columns(amount: AccountAmount) -> tuple[str, float | None]:
    if isinstance(amount, AmountRead):
        return "read", amount.value
    return ("not_reported" if isinstance(amount, AmountNotReported) else "unreadable"), None


class ReadingOrigin(Enum):
    LIVE = "live"
    BASELINE = "baseline"


def save_reading(db: sqlite3.Connection, record: dict[str, object], *,
                 origin: ReadingOrigin = ReadingOrigin.LIVE) -> int:
    account = record.get("account")
    at = parse_timestamp(record.get("at"))
    if not isinstance(account, str) or at is None or "http_status" in record:
        return 0
    if "fable_remaining" in record and record.get("remaining") is None and record.get("credits") is None:
        return 0
    reading = AccountReading(account, at, account_amount(record.get("remaining"), remaining=True),
                             account_amount(record.get("credits"), remaining=False))
    conflict = ("" if origin is ReadingOrigin.BASELINE else
                " ON CONFLICT(machine, account, at) DO UPDATE SET "
                + "remaining_state = excluded.remaining_state, remaining = excluded.remaining, "
                + "credits_state = excluded.credits_state, credits = excluded.credits "
                + "WHERE (remaining_state, remaining, credits_state, credits) IS NOT "
                + "(excluded.remaining_state, excluded.remaining, excluded.credits_state, excluded.credits)")
    insert = "INSERT OR IGNORE" if origin is ReadingOrigin.BASELINE else "INSERT"
    row = db.execute(insert + " INTO account_readings VALUES (?, ?, ?, ?, ?, ?, ?)" + conflict,
                     ("natedev", reading.account, reading.at.isoformat(),
                      *amount_columns(reading.remaining), *amount_columns(reading.credits)))
    return row.rowcount


def save_account_role(db: sqlite3.Connection, record: dict[str, object]) -> int:
    record = cast(dict[str, object], journal_entry(record))
    at = parse_timestamp(record.get("at"))
    role, label = record.get("role"), record.get("label")
    if at is None or not isinstance(role, str) or not isinstance(label, str):
        return 0
    row = db.execute("INSERT OR IGNORE INTO account_role_changes VALUES (?, ?, ?, ?)",
                     ("natedev", at.isoformat(), role, label))
    return row.rowcount


def collect_account_file(db: sqlite3.Connection, path: Path, family: LocalSourceFamily,
                         save: Callable[[sqlite3.Connection, dict[str, object]], int],
                         reader: IncrementalLogReader) -> LocalSourceResult:
    added = 0
    state: LocalReadState = CompleteSourceRead()
    try:
        size = path.stat().st_size
        previous = reader.cursor(db, "natedev", str(path))
        changed = size != previous
        if size < previous:
            previous = 0
        if changed:
            with db, path.open("rb") as source:
                completed = 0
                count = 0
                for offset, line in reader.lines(source):
                    if offset >= previous:
                        count += save(db, reader.fields(line))
                    completed = offset + len(line)
                reader.save_cursor(db, "natedev", str(path), completed)
            added = count
    except FileNotFoundError:
        state = MissingSource()
    except OSError:
        state = UnreadableSource()
    return LocalSourceResult(family, added, state)


def checkpoint_subject(subject: str) -> CheckpointSubject:
    match = re.fullmatch(r"checkpoint\(([^()]+)\): phase (.+?) — .+", subject)
    if match is None:
        return CheckpointPhaseNotNamed()
    return CheckpointPhaseNamed(match[1], match[2])


CheckpointPhases = dict[str, list[sqlite3.Row]]


def checkpoint_phases(db: sqlite3.Connection) -> CheckpointPhases:
    phases: CheckpointPhases = {}
    rows = db.execute("SELECT p.phase_id, p.machine, p.run_id, p.phase_instance_id, r.plan_doc, " +
                      "p.started_at, p.state, p.finished_at FROM phases p " +
                      "JOIN runs r ON r.machine = p.machine AND r.run_id = p.run_id " +
                      "ORDER BY p.started_at DESC, p.machine, p.phase_instance_id")
    for row in cast(Iterable[sqlite3.Row], rows):
        phases.setdefault(cast(str, row["phase_id"]), []).append(row)
    return phases


def checkpoint_mapping(phases: CheckpointPhases, subject: CheckpointSubject, at: datetime) -> CheckpointMapping:
    if isinstance(subject, CheckpointPhaseNotNamed):
        return UnmappedCheckpoint()
    stamp = at.isoformat()
    for row in phases.get(subject.phase_id, ()):
        if row["started_at"] > stamp:
            continue
        finished = cast(object, row["finished_at"])
        if row["state"] != "open" and (not isinstance(finished, str) or finished < stamp):
            continue
        plan_doc = cast(object, row["plan_doc"])
        if isinstance(plan_doc, str) and Path(plan_doc).name.removesuffix(".md") == subject.plan_slug:
            return MappedCheckpoint(cast(str, row["machine"]), cast(str, row["run_id"]),
                                    cast(str, row["phase_instance_id"]))
    return UnmappedCheckpoint()


def mapping_columns(mapping: CheckpointMapping) -> tuple[str, str | None, str | None, str | None]:
    if isinstance(mapping, MappedCheckpoint):
        return "mapped", mapping.machine, mapping.run_id, mapping.phase_instance_id
    return "unmapped", None, None, None


def collect_checkpoints(db: sqlite3.Connection, claude_repo: Path, production_docs: ProductionScope) -> LocalSourceResult:
    state: LocalReadState = CompleteSourceRead()
    added = 0
    try:
        try:
            record = staff.snapshot()
        except staff.StaffUnreadable as error:
            print(f"outcomes: {error}", file=sys.stderr)
            record = staff.StaffSnapshot(())
            state = PartialSourceRead()
        resolver = session_staff.RowResolver(record)
        candidates = (claude_repo, *(path for owner in production_owners(production_docs, record)
                                   for path in production_paths(owner, resolver=resolver)))
        # Repository discovery omits failures; retain them in this source's state.
        # A worktree removed after its merge is no failure: its commits stay in the shared repository.
        for candidate in candidates:
            if candidate.exists() and git_text(candidate, "rev-parse", "--git-common-dir") is None:
                state = PartialSourceRead()
        repos = repositories(claude_repo, production_docs, resolver=resolver)
        if not repos:
            state = PartialSourceRead()
        for repo in repos:
            try:
                result = subprocess.run(["git", "-C", str(repo), "log", "--all", "--format=%H%x00%ct%x00%s"],
                                        capture_output=True, text=True, check=False)
            except (OSError, UnicodeError):
                state = PartialSourceRead()
                continue
            if result.returncode:
                state = PartialSourceRead()
                continue
            with db:
                for line in result.stdout.splitlines():
                    parts = line.split("\x00", 2)
                    if len(parts) != 3 or not parts[2].startswith("checkpoint("):
                        continue
                    commit_id, seconds, text = parts
                    try:
                        at = datetime.fromtimestamp(int(seconds), timezone.utc)
                    except (ValueError, OverflowError, OSError):
                        continue
                    subject = checkpoint_subject(text)
                    row = db.execute("INSERT OR IGNORE INTO checkpoints VALUES (?, ?, ?, ?, 'unmapped', NULL, NULL, NULL)",
                                     (commit_id, at.isoformat(),
                                      subject.plan_slug if isinstance(subject, CheckpointPhaseNamed) else None,
                                      subject.phase_id if isinstance(subject, CheckpointPhaseNamed) else None))
                    added += row.rowcount
    except (OSError, UnicodeError):
        state = PartialSourceRead()
    with db:
        # Revisit stored commits too, so new history can map an unchanged repository.
        phases = checkpoint_phases(db)
        rows = db.execute("SELECT commit_id, at, plan_slug, phase_id FROM checkpoints")
        for row in cast(Iterable[sqlite3.Row], rows):
            slug = cast(object, row["plan_slug"])
            phase = cast(object, row["phase_id"])
            subject = (CheckpointPhaseNamed(slug, phase) if isinstance(slug, str) and isinstance(phase, str)
                       else CheckpointPhaseNotNamed())
            at = parse_timestamp(cast(str, row["at"]))
            if at is None:
                continue
            columns = mapping_columns(checkpoint_mapping(phases, subject, at))
            _ = db.execute("UPDATE checkpoints SET mapping = ?, machine = ?, run_id = ?, phase_instance_id = ? " +
                           "WHERE commit_id = ? AND (mapping, machine, run_id, phase_instance_id) IS NOT (?, ?, ?, ?)",
                           (*columns, row["commit_id"], *columns))
    return LocalSourceResult("checkpoints", added, state)


def collect(db: sqlite3.Connection, readings: Path, baseline_readings: Path, account_roles: Path,
            claude_repo: Path, production_docs: ProductionScope, reader: IncrementalLogReader) -> tuple[LocalSourceResult, ...]:
    return (collect_account_file(db, baseline_readings, "baseline_readings",
                                 lambda ledger, record: save_reading(ledger, record, origin=ReadingOrigin.BASELINE), reader),
            collect_account_file(db, readings, "readings", save_reading, reader),
            collect_account_file(db, account_roles, "account_roles", save_account_role, reader),
            collect_checkpoints(db, claude_repo, production_docs))
