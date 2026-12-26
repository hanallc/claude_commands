"""Independent copied repositories and CLI fixtures for the ledger subject suites."""

from __future__ import annotations

from scripts.agents import remote
from scripts.berth import work_name
from scripts.lib.fsync_test_support import disk_syncs_skipped
from scripts.lib.git_test_support import copy_fixture_file, make_fixture_repository, pack_fixture_repository

import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from collections.abc import Callable, Generator
from pathlib import Path
from contextlib import ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, ClassVar, TypedDict, cast, override
from unittest import mock
from scripts.style import _rule_request, rules
from scripts.style.style_config import StyleUnitAssignment
from scripts.style import style_config, style_ledger, style_reader
from scripts.style import style_rules
from scripts.style.style_next_adapter import PresentLedgerRevision
from scripts.style.ledger_migrations_test_support import MIGRATIONS
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.lint.memory_test_support import config_environment, write_config_fixture

if TYPE_CHECKING:
    from scripts.style import declarations


def run_import_check(repo: Path, *action: str) -> subprocess.CompletedProcess[str]:
    """Run one fixture command in a fresh process and report each late repository import."""
    # The test modules already import dependencies such as the list writer.
    script = r"""
import sys
from pathlib import Path
from unittest.mock import patch
from scripts.style import style_config, style_ledger

# The fixture shifts numeric settings. The installed reader uses protocol 1.
patch.object(style_config, "reader_protocol", return_value=1).start()
before = set()
def observe(action):
    def start(*args, **kwargs):
        if not before:
            before.update(sys.modules)
        return action(*args, **kwargs)
    return start

def issue_command(*args):
    command = list(args)
    if args[0] == "create":
        command.extend(["--template", str(Path.home() / "issue.yaml")])
    with patch.object(issue, "calling_showrunner", return_value="parent"):
        if issue.main(command):
            raise AssertionError(command)

if sys.argv[1] in ("next-phase", "gate"):
    from scripts.style import style_plan as plan
    from scripts.lib import berth_board
    catalog = Path.home().parent / "class-catalog/rust"
    classes = plan.mechanical_classes
    entries = classes.load(classes.CLASSES, frozenset(path.stem for path in catalog.glob("*.md")))
    action = "next_phase" if sys.argv[1] == "next-phase" else "gate"
    with (patch.object(classes, "classes", return_value=entries),
          patch.object(berth_board, "read_board", return_value=berth_board.Board(())),
          patch.object(plan.style_proposals, "renumber"),
          patch.object(plan, action, observe(getattr(plan, action)))):
        result = plan.main(sys.argv[1:])
else:
    with patch.object(style_ledger, "open_ledger", observe(style_ledger.open_ledger)):
        if sys.argv[1] == "held":
            result = style_ledger.main()
        else:
            from scripts.style import style_proposals as proposals
            issue = proposals.proposal_issue
            with (patch.object(proposals, "proposal_command", issue_command), patch.object(proposals, "renumber"),
                  patch.object(issue, "_file_list_report", wraps=issue._file_list_report) as report):
                result = proposals.main(sys.argv[1:])
                if sys.argv[1] == "file" and not issue.moved():
                    report.assert_called_once()
if not before:
    raise AssertionError("The command did not reach the observed action")
added = sorted(name for name in set(sys.modules) - before if name.startswith("scripts."))
if added:
    raise AssertionError("Late imports\n" + "\n".join(added))
sys.exit(result)
"""
    return subprocess.run([sys.executable, "-c", script, *action, "--repo", str(repo)],
                          cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, check=False)


def merged_not_built(result: style_ledger.TicketMergeResult) -> tuple[style_ledger.FindingNotBuilt, ...]:
    """Return the findings of a merge that held no reservation."""
    if not isinstance(result, tuple):
        raise AssertionError(f"expected a plain merge, got {result!r}")
    return result


STYLE_UNIT_NAMES = (
    "ancestor", "batch", "build", "built", "judge", "judging", "later", "legacy", "listed",
    "machine-read", "modules", "names", "names-second", "new", "other", "other-names",
    "other-values", "probe", "proposal", "queued", "read", "read-extra", "reader", "scope",
    "types", "values", "values-read", "reader1", "reader2", "reader3",
    "assigned", "candidate", "restamp", "worker", "drop", "holder-a", "holder-b",
    "other-crate", "third-names", "judge-values", "first-clean-1", "first-clean-2", "assign", "vanished", "merged", "dropped", "live",
)


DEFAULT_STYLE_ASSIGNMENTS = tuple(StyleUnitAssignment(family, (family,)) for family in (
    cast(rules.Family, "names"), cast(rules.Family, "values"),
    cast(rules.Family, "types"), cast(rules.Family, "modules"),
))


def write_style_units(document: Path, assignments: tuple[StyleUnitAssignment, ...] = DEFAULT_STYLE_ASSIGNMENTS) -> None:
    """Write the fixture's family assignments with the specified staff names."""
    table = "\n## Style units\n\n| Unit | Families | Open tickets |\n| --- | --- | --- |\n"
    table += "".join(f"| {row.unit} | {', '.join(row.families)} | {row.open_tickets} |\n" for row in assignments)
    text = document.read_text()
    section = re.search(r"(?m)^## Style units\s*$", text)
    if section:
        following = re.search(r"(?m)^#{1,2} ", text[section.end():])
        end = section.end() + following.start() if following else len(text)
        text = text[:section.start()] + table.lstrip("\n") + "\n" + text[end:]
    else:
        text += table
    _ = document.write_text(text)


def style_unit_id(name: str) -> str:
    """Return the native id supplied by the private style backend."""
    return fixture_runtime_id("style:" + name)


def ticket_owner_id(reference: str) -> str:
    """Resolve a unit name supplied by a private test fixture."""
    record = staff.initial_snapshot()
    if record.by_id(staff.StaffId(reference)) is not None:
        return reference
    rows = [row for row in record.find(kind="unit") if row.name == reference]
    if len(rows) == 1:
        return str(rows[0].id)
    return reference


def add_saved_reservation_path(ledger: style_ledger.Ledger, ticket: str, path: str,
                               role: style_ledger.ReservationRole) -> None:
    """Add an overlap to a saved plan to test later checks."""
    with closing(sqlite3.connect(ledger.database)) as connection, connection:
        _ = connection.execute("UPDATE ticket_reservations SET plan=json_insert(plan,'$.paths[#]',json(?)) WHERE ticket=?",
                               (json.dumps([path, role]), ticket))


@contextmanager
def legacy_overlapping_tickets() -> Generator[None]:
    """Seed ticket combinations that an earlier ledger allowed."""
    def plan(ledger: style_ledger.Ledger, ticket: style_ledger.TicketRecord, branch: str = "") -> style_ledger.TicketReservation:
        base = ledger._reservation_base(ticket, branch)  # pyright: ignore[reportPrivateUsage]
        return ledger._plan_assignment(ticket, base)  # pyright: ignore[reportPrivateUsage]

    with mock.patch.object(style_ledger.Ledger, "check_assignment_paths", plan):
        yield


@dataclass(frozen=True)
class _StaffRecordTemplate:
    """A written style staff record and the folders that its paths name."""
    root: Path
    repo: Path
    text: str


# The first fixture of each assignment set writes the record through the staff API.
# Later fixtures write the same record with their own folders in its paths.
_staff_records: dict[tuple[StyleUnitAssignment, ...], _StaffRecordTemplate] = {}


def _give_each_unit_a_worktree(record_file: Path, example: str) -> None:
    """Copy the worktree that the staff API wrote for one unit to each other unit, in one write.

    The staff API writes the whole record for each worktree, which is about 50 files for one fixture.
    """
    record = cast(dict[str, object], json.loads(record_file.read_text(encoding="utf-8")))
    units = [row for row in cast(list[dict[str, object]], record["rows"]) if row["kind"] == "unit"]
    worktree = next(cast(dict[str, str], row["worktree"]) for row in units if row["id"] == example)
    for row in units:
        row["worktree"] = {**worktree, "path": str(Path(worktree["path"]).with_name(f"unused-{row['name']}"))}
    _ = record_file.write_text(json.dumps(record), encoding="utf-8")


@contextmanager
def style_staff_fixture(root: Path, repo: Path,
                        assignments: tuple[StyleUnitAssignment, ...] = DEFAULT_STYLE_ASSIGNMENTS) -> Generator[None]:
    """Create private ticket owners for the copied repository."""
    record_file = root / "staff.json"
    with isolated_staff_file(record_file, {}), mock.patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}):
        document = repo / ".fixture-style-production.md"
        alias = repo / ".git/style-production.md"
        if not alias.is_symlink():
            alias.symlink_to(Path("..") / document.name)
        excludes = repo / ".git/info/exclude"
        with excludes.open("a", encoding="utf-8") as stream:
            _ = stream.write(f"\n/{document.name}\n")
        _ = document.write_text("# Style production\n- **Kind:** style\n- **Branch point:** main\n" +
                                "- **Merge branch:** main\n")
        write_style_units(document, assignments)
        template = _staff_records.get(assignments)
        if template is None:
            owner = fixture_member("showrunner", name="sample-style")
            members = (staff.SeedMember("owner", "showrunner", owner.name, owner.id, staff.RootSeedParent()), *(
                staff.SeedMember(name, "unit", name, staff.NewSeedMember(), staff.SeedParent("owner"), style_unit_id(name))
                for name in dict.fromkeys((*STYLE_UNIT_NAMES, *(row.unit for row in assignments)))
            ))
            units = staff.apply_seed(staff.SeedInput(tuple(members))).find(kind="unit", parent=owner.id)
            _ = staff.set_worktree(units[0].id, staff.RemovedWorktree(remote.local_machine(), root / ("unused-" + units[0].name)),
                                  expected=units[0].worktree)
            _ = staff.set_doc(owner.id, staff.LiveDoc(remote.local_machine(), document))
            _give_each_unit_a_worktree(record_file, str(units[0].id))
            _staff_records[assignments] = _StaffRecordTemplate(root, repo, record_file.read_text(encoding="utf-8"))
        else:
            text = template.text.replace(json.dumps(str(template.repo))[1:-1], json.dumps(str(repo))[1:-1])
            _ = record_file.write_text(text.replace(json.dumps(str(template.root))[1:-1], json.dumps(str(root))[1:-1]),
                                       encoding="utf-8")
        yield


# A release checkpoints the current worktree; each fake berth keeps its own board.
PARENT_FILE = "crates/alpha/src/a.rs"

RELEASE_BERTH = r'''#!__PYTHON__
import json, os, subprocess, sys
with open(os.environ["LEDGER_BERTH_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
path = os.environ["LEDGER_BOARD"]
board = json.load(open(path)) if os.path.exists(path) else {}
if sys.argv[1] == "release":
    if os.environ.get("CARGO_BERTH_SESSION_ID") != os.environ["LEDGER_BERTH_NAME"]:
        sys.exit("release requires the saved cargo-berth name")
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    board[sys.argv[2]] = {"status": "outstanding", "protected_tip": head}
    json.dump(board, open(path, "w"))
print(json.dumps({"payload": {"data": {"lifecycle": board.get(sys.argv[-2], {"status": "active"})}}}))
'''

MOVED_FILE = "crates/alpha/src/b.rs"

TWIN_FILE = "crates/alpha/src/c.rs"

PARENT = "pub struct Parent {\n    old: u32,\n}\n"

# The same declaration as PARENT: an inline module is not part of it.
TWIN = "#[cfg(test)]\nmod tests {\n    struct Parent {\n        old: u32,\n    }\n}\n"

TRAIT_METHOD = "pub trait Trait {\n    fn old(&self) -> u32;\n}\npub struct Type;\nimpl Trait for Type {\n    fn old(&self) -> u32 {\n        7\n    }\n}\n"

class StatusCell(TypedDict):
    rule: str
    path: str
    crate: str
    state: str

class LedgerStatus(TypedDict):
    cells: list[StatusCell]
    unclassified_rules: list[str]

class SummaryReport(TypedDict):
    rules_done: int
    rules_total: int
    unclassified_rules: int
    cells_current_pct: float
    stale: int
    proposals: int
    waiting_to_merge_back: int
    oldest_waiting: str | None
    synced_at: str
    synced_tip: str

def remove_generation_schema(connection: sqlite3.Connection) -> None:
    """Reconstruct the pre-30 judgment schema before a fixture tests an older upgrade."""
    _ = connection.execute("DROP VIEW active_judgments")
    _ = connection.execute("DROP TABLE rule_generations")
    _ = connection.execute("ALTER TABLE judgments DROP COLUMN generation")
    remove_finding_anchor_schema(connection)
    # Migration 29's view exists on copies that have already run it.
    for statement in MIGRATIONS[29].split(";"):
        if statement.strip():
            _ = connection.execute(statement)


def remove_finding_anchor_schema(connection: sqlite3.Connection) -> None:
    """A pre-32 fixture has no recorded source anchors."""
    _ = connection.execute("DROP TABLE ticket_counter")
    _ = connection.execute("ALTER TABLE held_findings DROP COLUMN anchor_commit")
    _ = connection.execute("ALTER TABLE held_findings DROP COLUMN followed_from_commit")


# An older schema has none of these. Each open of the ledger makes them again.
LEDGER_GUARDS = ("guard_finding_delete", "guard_withdrawing_judgment_delete", "guard_finding_withdrawal",
                 "guard_ticket_decision", "finding_withdrawing_judgment")
LAST_DECISION_REFUSAL = "a ticket keeps at least one decision with a finding: drop the ticket"


def remove_ledger_guards(connection: sqlite3.Connection, *names: str) -> Callable[[], None]:
    """Remove these guards from a fixture's own ledger. Call the result to put them back after the damage."""
    guards: list[str] = []
    for name in names:
        kind, sql = cast(tuple[str, str], connection.execute(
            "SELECT type,sql FROM sqlite_schema WHERE name=?", (name,)).fetchone())
        _ = connection.execute(f"DROP {kind} {name}")
        guards.append(sql)

    def put_back() -> None:
        for sql in guards:
            _ = connection.execute(sql)
    return put_back


def seeded_ledger_init(seed: Path) -> Callable[..., None]:
    """Copy a migrated empty ledger to where a writable ledger would create a new one.

    The seed holds the bytes that the migrations write to a new database, so the ledger opens the same schema.
    """
    create = cast(Callable[..., None], style_ledger.Ledger.__init__)

    def init(ledger: style_ledger.Ledger, repo: Path, database: Path, **options: object) -> None:
        writable = options.get("access", style_ledger.LedgerAccess.READ_WRITE) == style_ledger.LedgerAccess.READ_WRITE
        if writable and not database.exists():
            database.parent.mkdir(parents=True, exist_ok=True)
            staged = database.with_name(f".{database.name}.seed")
            _ = shutil.copyfile(seed, staged)
            try:
                os.link(staged, database)
            except FileExistsError:
                pass
            finally:
                staged.unlink()
        create(ledger, repo, database, **options)

    return init


TICKET_OPERATIONS = frozenset({
    "decide-build-inputs", "decide-finding-anchor", "decide-checkpoint", "decide-coverage",
    "decide-finding-list", "decide-finding-marks", "decide-handoff", "decide-history",
    "build-change", "decide-reservation-plan", "decide-reservation-finish",
    "decide-plan", "decide-proof-rows", "decide-shared", "decide-withdrawal", "handoff",
})


def _ticket_actions(sql: str) -> set[str]:
    match = re.search(r"style_ticket_write\(\s*'([^']+)'\s*,\s*(.*)", sql, re.DOTALL)
    if not match:
        raise AssertionError(f"Cannot read ticket SQL {sql[:120]}")
    action, value = match.groups()
    if action not in TICKET_OPERATIONS:
        return {action}
    if value.startswith("json_array(json_object('reservation'"):
        return {f"{action}/reservation"}
    payload = cast(object, json.loads(value[1:value.rindex("'")].replace("''", "'")))
    if action == "build-change":
        change = style_reader.json_object(payload)
        effects = style_reader.json_list(change["effects"]) if "effects" in change else [change["effect"]]
        return {f"{action}/{next(iter(style_reader.json_object(effect)))}" for effect in effects}
    if action == "decide-reservation-plan":
        payload = style_reader.json_object(style_reader.json_list(payload)[0])["change"]
    elif action == "decide-reservation-finish":
        payload = style_reader.json_list(payload)[2]
    elif action == "handoff":
        payload = style_reader.json_object(payload)["change"]
    elif action != "decide-plan":
        values = style_reader.json_list(payload)
        payload = values[1 if action in ("decide-history", "decide-withdrawal") else 0]
    if isinstance(payload, str):
        operation = payload
    else:
        row = style_reader.json_object(payload)
        if action == "decide-proof-rows":
            operation = str(row["operation"])
            if operation == "build":
                operation += "/" + next(iter(style_reader.json_object(row["decision"])))
        elif action == "decide-finding-anchor":
            operation = str(row["read"])
        elif action == "decide-handoff" and "plan" in row:
            plan = row["plan"]
            operation = "plan/" + (plan if isinstance(plan, str) else next(iter(style_reader.json_object(plan))))
        else:
            operation = next(iter(row))
    return {f"{action}/{operation}"}


@contextmanager
def _ticket_trace(statements: list[str], observe: Callable[[str], None]) -> Generator[None]:
    """Trace new writers and the memory writer even when a prior test filled the cache."""
    connections: set[sqlite3.Connection] = set()
    initialize = style_reader.TicketWriter.__init__

    def trace(sql: str) -> None:
        observe(sql)
        if sql.lstrip().startswith("SELECT style_ticket_write("):
            statements.append(sql)

    def attach(connection: sqlite3.Connection) -> None:
        if connection not in connections:
            connection.set_trace_callback(trace)
            connections.add(connection)

    def load(writer: style_reader.TicketWriter, connection: sqlite3.Connection, *, migrate: bool = False) -> None:
        attach(connection)
        initialize(writer, connection, migrate=migrate)

    def cached(module: object, name: str) -> Callable[[], style_reader.TicketWriter]:
        factory = cast(Callable[[], style_reader.TicketWriter], getattr(module, name))

        def get() -> style_reader.TicketWriter:
            writer = factory()
            attach(writer.connection)
            return writer
        return get

    with (mock.patch.object(style_reader.TicketWriter, "__init__", load),
          mock.patch.object(style_ledger, "inventory_writer", cached(style_ledger, "inventory_writer"))):
        try:
            yield
        finally:
            for db in connections:
                try:
                    db.set_trace_callback(None)
                except sqlite3.ProgrammingError:
                    # The operation closed its own connection.
                    continue


@contextmanager
def _writes_after_each_read(database: Path) -> Generator[None]:
    """Let another session write after each read of the Rust writer. A write lock of the writer keeps it out."""
    writes = 0
    # One connection, with its journal in memory, does not make two files for each write.
    peer = sqlite3.connect(database, timeout=0)
    _ = peer.execute("PRAGMA journal_mode=MEMORY").fetchall()  # An unread row keeps the connection from a commit.

    def after[**P, T](read: Callable[P, T]) -> Callable[P, T]:
        def run(*args: P.args, **options: P.kwargs) -> T:
            nonlocal writes
            result = read(*args, **options)
            try:
                with peer:
                    _ = peer.execute("UPDATE ledger_revision SET revision=revision+1")
                writes += 1
            except sqlite3.OperationalError as error:
                if str(error) != "database is locked":
                    raise
            return result
        return run

    decide = cast(Callable[..., object], getattr(style_ledger, "_decision"))
    with (closing(peer), mock.patch.object(style_ledger, "_decision", after(decide)),
          mock.patch.object(_rule_request, "read", after(_rule_request.read))):
        yield
    if not writes:
        raise AssertionError("The other session did not write")


@dataclass(frozen=True)
class _Refusal:
    message: str


_ticket_results = Path(__file__).with_name("ticket_results")
_checkout = str(Path(__file__).resolve().parents[2])
_variable = re.compile(
    r"(?P<clock>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+\+00:00)"
    + r"|(?P<native>\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b)"
    + r"|(?P<token>\b[0-9a-f]{32}\b)"
    + r"|(?P<git>\b[0-9a-f]{40}\b)|(?P<digest>\b[0-9a-f]{64}\b)"
    + r"|(?P<printed>\b[0-9a-f]{7,12} at \d\d:\d\d [A-Z0-9+-]+|\boldest \d\d:\d\d|\bopened \w{3} \d\d:\d\d [A-Z0-9+-]+)"
)


@dataclass(frozen=True)
class _TicketResult:
    reply: object
    writes: tuple[str, ...]
    rows: Counter[str]
    before: int
    after: int


def _masked(text: str) -> str:
    """Give the order of a text independently of the values that change in each run."""
    return _variable.sub(lambda match: f"<{match.lastgroup}>", text)


def _reply(value: object, revision: int) -> str:
    """Sort mappings and sets, including those inside a decision. Name the revision only where its type or row holds it."""
    if isinstance(value, PresentLedgerRevision) and value.value == revision:
        return "<revision>"
    if isinstance(value, str):
        return repr(value).replace(f'INSERT INTO "ledger_revision" VALUES(1,{revision});',
                                   'INSERT INTO "ledger_revision" VALUES(1,<revision>);')
    if isinstance(value, datetime):
        return f"datetime({value.isoformat(timespec='microseconds')})"
    if is_dataclass(value) and not isinstance(value, type):
        parts = [f"{field.name}={_reply(cast(object, getattr(value, field.name)), revision)}"
                 for field in fields(value) if field.compare or field.repr]
        # Include the public properties in the stored answer.
        if isinstance(value, style_ledger.TicketReservation):
            parts.append(f"editable_paths={_reply(value.editable_paths, revision)}")
        if isinstance(value, style_ledger.RuleCounts):
            parts.append(f"complete={value.complete}")
        return type(value).__name__ + "(" + ", ".join(parts) + ")"
    if isinstance(value, dict):
        pairs = [f"{_reply(k, revision)}: {_reply(v, revision)}" for k, v in cast(dict[object, object], value).items()]
        return "{" + ", ".join(sorted(pairs, key=_masked)) + "}"
    if isinstance(value, (frozenset, set)):
        items = sorted((_reply(item, revision) for item in cast(set[object] | frozenset[object], value)), key=_masked)
        if not items:
            return "frozenset()" if isinstance(value, frozenset) else "set()"
        group = "{" + ", ".join(items) + "}"
        return f"frozenset({group})" if isinstance(value, frozenset) else group
    if isinstance(value, (tuple, list)):
        parts = [_reply(item, revision) for item in cast(tuple[object, ...] | list[object], value)]
        if isinstance(value, list):
            return "[" + ", ".join(parts) + "]"
        return "(" + ", ".join(parts) + (",)" if len(parts) == 1 else ")")
    return repr(value)


def _ticket_changes(root: Path, seed: Counter[str], results: list[_TicketResult]) -> list[str]:
    """Keep one name for each value across the reply, row changes and reopened ledger."""
    names: dict[str, str] = {}
    counts: Counter[str] = Counter()

    def name(match: re.Match[str]) -> str:
        value = match.group()
        kind = str(match.lastgroup)
        if value not in names:
            counts[kind] += 1
            names[value] = f"<{kind}{counts[kind]}>"
        return names[value]

    def known(row: str) -> str:
        """Order the rows by the names given so far, then by their text without the new values."""
        return _variable.sub(lambda match: names.get(match.group(), f"<{match.lastgroup}>"), row)

    lines: list[str] = []

    def add(line: str) -> None:
        lines.append(_variable.sub(name, line.replace(str(root), "<root>").replace(_checkout, "<checkout>")))

    for result in results:
        add("reply " + _reply(result.reply, result.before))
        add(" ".join(("writes", *result.writes)))
        add("revision " + ("same" if result.before == result.after else "changed"))
        for sign, rows in (("-", seed - result.rows), ("+", result.rows - seed)):
            for row in sorted(rows.elements(), key=known):
                add(sign + " " + row.removeprefix("INSERT INTO ").removesuffix(";"))
        seed = result.rows
    return lines


class TicketResultCase(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()
    ticket_sql: list[str] | None = None
    other_writer: bool = False
    _result_number: int = 0

    refusal_errors: ClassVar[tuple[type[Exception], ...]] = (style_ledger.LedgerError,)

    def refusal(self, operation: Callable[[], object]) -> str:
        with self.assertRaises(self.refusal_errors) as error:
            _ = operation()
        return str(error.exception)

    def observe_ticket_sql(self, sql: str) -> None:
        if self.ticket_sql is not None:
            self.ticket_sql.append(sql)

    def ledger_contents(self, ledger: style_ledger.Ledger) -> tuple[str, ...]:
        """Each saved row. The revision counts the writes of another session too, so it is absent beside one."""
        with closing(sqlite3.connect(ledger.database)) as connection:
            return tuple(line for line in connection.iterdump()
                         if not (self.other_writer and line.startswith('INSERT INTO "ledger_revision"')))

    def _check_ticket_result(self, key: str, lines: list[str]) -> None:
        path = _ticket_results / (type(self).__module__.split(".")[-1] + ".json")
        cases = cast(dict[str, list[str]], json.loads(path.read_text()))
        if key not in cases:
            raise KeyError(f"Missing ticket result {key} in {path}")
        self.assertEqual(cases[key], lines, key)

    def check_recorded_tickets(self, seed: style_ledger.Ledger, actions: tuple[str, ...],
                               exercise: Callable[[style_ledger.Ledger], object], *,
                               proves: tuple[str, ...] = (), read_only: bool = False, other_writer: bool = False,
                               resume: tuple[tuple[str, ...], Callable[[style_ledger.Ledger], object]] | None = None) -> None:
        """Check the Rust write order, proof actions and saved result.

        With other_writer, the command runs once more, and another session writes after each read without the write lock.
        """
        write = style_reader.TicketWriter.write
        recorded_at = datetime.now(timezone.utc).isoformat()

        self._result_number += 1
        key = f"{type(self).__name__}.{self._testMethodName}.{self._result_number}"

        def rows(ledger: style_ledger.Ledger) -> Counter[str]:
            return Counter(line for line in self.ledger_contents(ledger)
                           if line.startswith("INSERT INTO") and '"ledger_revision"' not in line)

        def run(database: Path, expected: tuple[str, ...],
                operation: Callable[[style_ledger.Ledger], object], names: tuple[str, ...]) -> _TicketResult:
            statements: list[str] = []
            with (mock.patch.object(style_config, "reader_protocol", return_value=1),
                  mock.patch.object(style_ledger, "_now", return_value=recorded_at),
                  mock.patch.object(style_reader.TicketWriter, "write", autospec=True, side_effect=write) as writer,
                  _ticket_trace(statements, self.observe_ticket_sql),
                  closing(style_ledger.Ledger(self.repo, database)) as ledger,
                  _writes_after_each_read(database) if self.other_writer else nullcontext()):
                before = ledger.revision()
                statements.clear()
                try:
                    result = operation(ledger)
                except style_ledger.LedgerError as error:
                    result = _Refusal(str(error))
                called = {action for sql in statements for action in _ticket_actions(sql)}
                self.assertTrue(called, "Rust called no ticket action")
                self.assertTrue(names or expected, "Name the actions of the operation")
                self.assertFalse(set(names) - called, f"Missing ticket actions {sorted(set(names) - called)}")
                after = ledger.revision()
                if read_only:
                    self.assertIsNotNone(result, "A read-only operation needs a result")
                    if not self.other_writer:
                        self.assertEqual(after, before)
                else:
                    self.assertNotEqual(after, before)
                writes = tuple(cast(str, call.args[1]) for call in writer.call_args_list)
                self.assertEqual(writes, expected)
                return _TicketResult(result, writes, rows(ledger), before, after)

        def outcome(name: str) -> list[_TicketResult]:
            database = self.root / f"{name}.sqlite"
            with closing(sqlite3.connect(seed.database)) as original, closing(sqlite3.connect(database)) as copy:
                original.backup(copy)
            steps = [run(database, actions, exercise, proves)]
            if resume:
                steps.append(run(database, *resume, ()))
            return steps

        original_rows = rows(seed)
        alone = outcome(f"result-{self._result_number}")
        self._check_ticket_result(key, _ticket_changes(self.root, original_rows, alone))
        if other_writer:
            with mock.patch.object(self, "other_writer", True):
                beside = outcome("beside-writer")
            self.assertEqual([(step.reply, step.rows) for step in alone], [(step.reply, step.rows) for step in beside])


@contextmanager
def private_ticket_reader() -> Generator[None]:
    """Give one test its own shared ticket reader.

    The reader keeps the environment and the working folder of its start. Enter this after the environment patches and
    after the cleanup that removes the folders. The reader then closes before the test removes its folders.
    """
    with (ExitStack() as lifetime,
          mock.patch.object(_rule_request, "_history_lifetime", lifetime),
          mock.patch.object(_rule_request, "_history_reader", None),
          mock.patch.object(_rule_request, "_history_binary", None),
          mock.patch.object(_rule_request, "_history_requirements", "")):
        yield


class LedgerTestCase(TicketResultCase):
    rule_dir: Path = Path()

    initial_tip: str = ""

    sources: tuple[str, ...] = (
        "crates/alpha/src/lib.rs", "crates/alpha/src/other.rs",
        "crates/beta/src/lib.rs", "crates/beta/src/other.rs",
    )

    template_repo: Path = Path()
    template_tip: str = ""
    staff_seed: ClassVar[str] = ""
    ledger_seed: ClassVar[Path] = Path()

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        # A busy disk can hold each sync for seconds, and no fixture must survive a power failure.
        _ = cls.enterClassContext(disk_syncs_skipped())
        cls.template_repo = Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "sample"
        config = cls.template_repo.parent / "config"
        _ = write_config_fixture(config / "style_ledger.conf", "# whole: 1..\nwrite.lock_attempts=3\n")
        _ = config_environment(config)
        _ = cast(object, cls.enterClassContext(mock.patch.dict(os.environ, {"CONF_DIR": str(config)})))
        fixture = cls(methodName="runTest")
        fixture.repo = cls.template_repo
        make_fixture_repository(cls.template_repo, "Ledger tests", "ledger-tests@example.invalid")
        fixture.write("Cargo.toml", '[workspace]\nmembers = ["crates/alpha", "crates/beta"]\nresolver = "2"\n')
        for member in ("alpha", "beta"):
            fixture.write(
                f"crates/{member}/Cargo.toml",
                f'[package]\nname = "{member}"\nversion = "0.1.0"\nedition = "2021"\n',
            )
        for source in fixture.sources:
            fixture.write(source, "pub fn value() -> u32 { 1 }\n" +
                       ("mod a; mod b; mod c; mod other;\n" if source.endswith("src/lib.rs") else ""))
        fixture.write("vendor/third-party/src/lib.rs", "pub fn external() {}\n")
        fixture.write("crates/alpha/vendor/embedded.rs", "pub fn embedded() {}\n")
        fixture.write("README.md", "A sample workspace\n")
        cls.template_tip = fixture.commit("Create workspace")
        pack_fixture_repository(cls.template_repo)
        with style_staff_fixture(cls.template_repo.parent, cls.template_repo):
            cls.staff_seed = (cls.template_repo.parent / "staff.json").read_text(encoding="utf-8")
        cls.ledger_seed = cls.template_repo.parent / "ledger-seed.sqlite"
        style_ledger.Ledger(cls.template_repo, cls.ledger_seed).close()

    @override
    def setUp(self) -> None:
        self.root: Path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo: Path = self.root / "sample"
        self.rule_dir = self.root / "nate_style" / "rust"
        _ = shutil.copytree(self.template_repo, self.repo, symlinks=True, copy_function=copy_fixture_file)
        self.rule_dir.mkdir(parents=True)
        self.initial_tip = self.template_tip
        record = cast(dict[str, object], json.loads(self.staff_seed))
        for member in cast(list[dict[str, object]], record["rows"]):
            for field in ("doc", "worktree"):
                if field in member:
                    location = cast(dict[str, str], member[field])
                    relative = Path(location["path"]).relative_to(self.template_repo.parent)
                    location["path"] = str(self.root / relative)
        _ = (self.root / "staff.json").write_text(json.dumps(record), encoding="utf-8")
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HERDR_BIN": MISSING_HERDR_BIN,
            "STYLE_LEDGER_STATE_DIR": str(self.root / "state"),
            "STYLE_HISTORY_NATE_STYLE_DIR": str(self.rule_dir.parent),
        })))
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.rule_dir.parent))
        _ = self.enterContext(private_ticket_reader())
        _ = self.enterContext(mock.patch.object(style_ledger.Ledger, "__init__", seeded_ledger_init(self.ledger_seed)))

    def git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *arguments], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def write(self, relative: str, content: str) -> None:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(content)

    def in_worktree(self, relative: str) -> bool:
        return os.path.lexists(self.repo / relative)

    def commit(self, message: str) -> str:
        _ = self.git("add", "--all")
        summary = self.git("-c", "core.abbrev=no", "commit", "-m", message)
        # The summary line names the new commit in full, so no rev-parse process is needed.
        named = re.match(r"\[.*? ([0-9a-f]{40,64})\] ", summary)
        if named is None:
            raise AssertionError(f"git commit printed no commit id: {summary}")
        return named.group(1)

    def rule(self, name: str, metadata: str = "tier: C\nfamily: names\ninput_scope: file\n") -> str:
        _ = (self.rule_dir / f"{name}.md").write_text(f"---\n{metadata}---\n# {name}\n")
        return f"global:rust/{name}.md"

    def blob(self, rule_id: str) -> str:
        parent_id = rule_id.removesuffix("#uncovered")
        return next(rule.blob for rule in rules.load_rules(self.repo) if rule.rule_id == parent_id)

    def cli_command(self, arguments: tuple[str, ...]) -> list[str]:
        prefix = 2 if arguments[0] in ("ticket", "handoff", "tip", "held", "unit") else 1
        return [str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(style_ledger.__file__)), *arguments[:prefix],
                "--repo", str(self.repo), *arguments[prefix:]]

    @contextmanager
    def tip_builds(self) -> Generator[mock.MagicMock]:
        """Spy on each tip build."""
        builder = cast(Callable[[Path, str], style_ledger.RepositoryTip], vars(style_ledger)["_tip"])
        with mock.patch.object(style_ledger, "_tip", wraps=builder) as builds:
            yield builds

    def cli(self, *arguments: str, success: bool = True) -> subprocess.CompletedProcess[str]:
        # main owns and closes its ledger each call; only argparse's argv is process-global.
        # Rule paths are patched in setUp. The footprint caches contain immutable text only.
        command = self.cli_command(arguments)
        output, errors = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(sys, "argv", command[1:]), redirect_stdout(output), redirect_stderr(errors):
            try:
                style_ledger.main()
            except SystemExit as error:
                if isinstance(error.code, int):
                    code = error.code
                elif error.code is not None:
                    print(error.code, file=sys.stderr)
                    code = 1
        result = subprocess.CompletedProcess(command, code, output.getvalue(), errors.getvalue())
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def subprocess_cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Keep the script guard, imports, and persisted CLI writes covered end to end."""
        result = subprocess.run(self.cli_command(arguments), capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def set_tip(self, tip: str) -> None:
        _ = self.cli("set-tip", "--tip", tip)

    def record(
        self, rule_id: str, path: str, commit: str, verdict: str = "clean", *,
        rule_blob: str = "", detail: str = "", ticket: str = "27001",
        input_scope: style_ledger.DeclaredInputScope = style_ledger.DeclaredInputScope.RULE,
    ) -> None:
        _ = self.cli(
            "record", "--rule", rule_id, "--path", path, "--commit", commit,
            "--rule-blob", rule_blob or self.blob(rule_id), "--verdict", verdict,
            "--detail", detail, "--ticket", ticket, "--worker", "test-worker", "--input-scope", input_scope,
        )

    def ledger(self) -> style_ledger.Ledger:
        ledger = style_ledger.open_ledger(self.repo)
        self.addCleanup(ledger.close)
        return ledger

    def judgment_rows(self, database: Path) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(database)) as connection, connection:
            return cast(list[tuple[object, ...]], connection.execute("SELECT * FROM judgments ORDER BY id").fetchall())

    def site_fixture(self, family: rules.Family = "names", *, rule_name: str = "site-rule", tier: rules.Tier = "C",
                     scope: str = "file", source: str = "fn work() {\n    let old = 791;\n}\n",
                     line: int = 2, before: str = "old", kind: style_ledger.FindingKind = "rename",
                     keep_ticket_open: bool = False,
                     ) -> tuple[style_ledger.Ledger, str, style_ledger.HeldFinding]:
        rule = self.rule(rule_name, f"tier: {tier}\nfamily: {family}\ninput_scope: {scope}\n")
        self.write(PARENT_FILE, source)
        tip = self.commit("Source site")
        ledger = self.ledger()
        ledger.set_tip(tip)
        ledger.ticket_add("4001", ticket_owner_id("judge"), "read", family, "crates/alpha", [PARENT_FILE], [rule])
        ledger.ticket_assign("4001", "main")
        _ = ledger.ticket_base("4001")
        finding = ledger.hold(rule, PARENT_FILE, line, source.splitlines()[line - 1], kind, before, "fresh",
                              self.blob(rule), "4001")
        ledger.record(rule, PARENT_FILE, tip, self.blob(rule), "held", ticket="4001", worker="test",
                      input_scope=style_ledger.DeclaredInputScope.RULE)
        if not keep_ticket_open:
            ledger.ticket_drop("4001")
        ledger.file_held(finding.finding_id, self.root / "decision.md")
        return ledger, rule, ledger.named_held([finding.finding_id])[0]

    def expected_site(self, ledger: style_ledger.Ledger, finding: style_ledger.HeldFinding,
                      path: str, line: int) -> style_ledger.UnchangedSite:
        anchor = ledger.finding_anchor(finding)
        self.assertIsInstance(anchor, style_ledger.FindingAnchor)
        assert isinstance(anchor, style_ledger.FindingAnchor)
        return style_ledger.UnchangedSite(path, line, anchor)

    def site_with_comment_checkpoint(self) -> tuple[style_ledger.Ledger, style_ledger.HeldFinding, str, str]:
        """A real judgment at base, before its read ticket adds a leading comment."""
        ledger, _, finding = self.site_fixture(
            source="fn work(old: usize) -> usize { old }\n", line=1, keep_ticket_open=True)
        base = self.git("rev-parse", "HEAD")
        checkpoint = self.commit_tip(ledger, {PARENT_FILE: "// Judging ticket's comment.\nfn work(old: usize) -> usize { old }\n"})
        ledger.ticket_checkpoint("4001", checkpoint)
        ledger.ticket_drop("4001")
        return ledger, finding, base, checkpoint

    def assert_extern_owner_move_refused(self, work: str) -> None:
        source = ("fn container() {\n    extern fn first() {\n        " + work
                  + " work() {\n            let old = 791;\n        }\n    }\n    extern fn second() {}\n}\n")
        ledger, _, finding = self.site_fixture(source=source, line=4)
        # Establish that the qualified items are readable, rather than merely refusing the whole file.
        tip = self.commit_tip(ledger, {PARENT_FILE: "// header\n" + source})
        self.assertEqual(ledger.finding_site(finding, tip), self.expected_site(ledger, finding, PARENT_FILE, 5))
        moved = ("fn container() {\n    extern fn first() {}\n    extern fn second() {\n        " + work
                 + " work() {\n            let old = 791;\n        }\n    }\n}\n")
        tip = self.commit_tip(ledger, {PARENT_FILE: moved})
        self.assertIsInstance(ledger.finding_site(finding, tip), style_ledger.NeedsJudgment)
        _ = ledger.follow_declarations([finding.finding_id], tip, lambda _: True)
        self.assertEqual(ledger.named_held([finding.finding_id])[0].follow, style_ledger.NotFollowed())

    def record_reads(
        self, rule: str, path: str, commit: str, reads: tuple[str, ...], *,
        verdict: str = "clean", ticket: str = "outside",
    ) -> None:
        _ = self.cli(
            "record", "--rule", rule, "--path", path, "--commit", commit,
            "--rule-blob", self.blob(rule), "--verdict", verdict, "--ticket", ticket,
            "--worker", "test", "--input-scope", "rule", "--reads", *reads,
        )

    def cells(self, rule_id: str) -> list[style_ledger.Cell]:
        ledger = self.ledger()
        return list(ledger.cells(rule=rule_id))

    def states(self, rule_id: str) -> dict[str, str]:
        return {cell.path: cell.state for cell in self.cells(rule_id)}

    def lint(self, tip: str, tool: str, passed: bool, diagnostics: dict[str, int]) -> None:
        diagnostic_file = self.root / "diagnostics.json"
        _ = diagnostic_file.write_text(json.dumps(diagnostics))
        _ = self.cli(
            "lint-record", "--tip", tip, "--tool", tool,
            "--passed", "1" if passed else "0", "--diagnostics", str(diagnostic_file),
        )

    def summary_report(self) -> SummaryReport:
        return cast(SummaryReport, json.loads(self.cli("summary", "--json").stdout))

    def add_ticket(self, ticket: str, rule_ids: list[str], kind: str = "read", unit: str = "read") -> None:
        _ = self.cli(
            "ticket", "add", "--id", ticket, "--unit", unit, "--kind", kind,
            "--family", "names", "--crate", "crates/alpha",
            "--files", json.dumps(list(self.sources[:2])), "--rules", json.dumps(rule_ids),
        )

    def hold_finding(self, rule: str, line: int, *, ticket: str = "36001", rule_blob: str = "") -> str:
        return self.cli(
            "held", "add", "--rule", rule, "--path", self.sources[0], "--line", str(line),
            "--text", f"pub fn old_name_{line}() {{}}", "--kind", "rename", "--before", "old_name",
            "--after", "new_name", "--rule-blob", rule_blob or self.blob(rule), "--ticket", ticket,
        ).stdout.strip()

    def decision_findings(self) -> tuple[str, Path, tuple[str, ...]]:
        rule = self.rule("decision")
        ledger = self.ledger()
        issue = self.root / "decision.md"
        identities: list[str] = []
        for index, path in enumerate(self.sources[:2]):
            finding = ledger.hold(rule, path, index + 1, "required change", "rename", "Outcome::Old", "Outcome::New",
                                  self.blob(rule), "outside")
            ledger.file_held(finding.finding_id, issue)
            identities.append(finding.finding_id)
        return rule, issue, tuple(identities)

    def built_time(self, ledger: style_ledger.Ledger, finding_id: str) -> str:
        with closing(sqlite3.connect(ledger.database)) as connection:
            row = cast(tuple[str], connection.execute(
                "SELECT built_at FROM held_findings WHERE finding_id=?", (finding_id,),
            ).fetchone())
        return row[0]

    def checkpointed_decision_ticket(self) -> tuple[style_ledger.Ledger, str, Path, tuple[str, ...], str]:
        """A checkpointed proposal that applied both of its approved enum renames."""
        rule, issue, ids = self.decision_findings()
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", list(self.sources[:2]), [rule],
                          proposal=str(issue), finding_ids=ids)
        ledger.ticket_assign("1", "main")
        for path in self.sources[:2]:
            self.write(path, "pub enum Outcome { New }\n")
        checkpoint = self.commit("Apply both approved renames")
        ledger.set_tip(checkpoint, "main")
        ledger.ticket_checkpoint("1", checkpoint)
        return ledger, rule, issue, ids, checkpoint

    def withdrawn_checkpointed_ticket(self) -> tuple[style_ledger.Ledger, str, Path, tuple[str, ...], str]:
        """Reproduce the old withdrawal transaction's durable evidence after a checkpoint."""
        ledger, rule, issue, ids, checkpoint = self.checkpointed_decision_ticket()
        ledger.ticket_drop("1")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET updated_at='withdrawal-time' WHERE id='1'")
            _ = connection.executemany("INSERT INTO rule_body_withdrawals VALUES (?,?)", [(id, "new-body") for id in ids])
            _ = connection.executemany(
                "UPDATE held_findings SET state='withdrawn',build_ticket='',updated_at='withdrawal-time' WHERE finding_id=?",
                [(id,) for id in ids])
        return ledger, rule, issue, ids, checkpoint

    def assert_build_time_survives_reading(self, ledger: style_ledger.Ledger, finding_id: str) -> None:
        self.assertEqual(self.built_time(ledger, finding_id), "2026-10-27T10:00:00+00:00")
        with mock.patch.object(style_ledger, "_now", return_value="2026-10-28T11:00:00+00:00"):
            ledger.record_person_applied({finding_id: style_ledger.ReadByPerson("reader")})
        self.assertEqual(self.built_time(ledger, finding_id), "2026-10-27T10:00:00+00:00")

    def refill_result(self, database: Path, unit: str = "names") -> tuple[str, str, str, int, int, int, int]:
        with closing(sqlite3.connect(database)) as connection:
            return cast(tuple[str, str, str, int, int, int, int], connection.execute(
                "SELECT at,outcome,split_at,ready,changed,structure,other FROM refill_results WHERE unit=?", (unit,),
            ).fetchone())

    def file_rename_finding(self) -> tuple[style_ledger.HeldFinding, Path]:
        """A filed file rename of crates/alpha/src/ledger/lock.rs to mutation_lock.rs, and its decision."""
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root / "runtime")})))
        rule = self.rule("file-rename")
        self.write("crates/alpha/src/ledger/lock.rs", "pub struct MutationLock;\n")
        _ = self.commit("Add the lock module")
        ledger = self.ledger()
        issue = self.root / "decision.md"
        finding = ledger.hold(rule, "crates/alpha/src/ledger/lock.rs", 1, "pub struct MutationLock;", "rename",
                              "The file contains MutationLock.",
                              "Rename ledger/lock.rs to ledger/mutation_lock.rs; update ledger/mod.rs",
                              self.blob(rule), "outside")
        ledger.file_held(finding.finding_id, issue)
        return finding, issue

    def judging_ticket(self, ledger: style_ledger.Ledger, rule: str, *paths: str) -> str:
        """Record the source revision before holding a fixture finding, independently of its build ticket."""
        identity = ledger.next_ticket_id()
        ledger.ticket_add(identity, ticket_owner_id("judging"), "read", "names", ".", list(paths), [rule])
        ledger.ticket_assign(identity, "main")
        _ = ledger.ticket_base(identity)
        return identity

    def binding_ticket(self, source: str, pairs: tuple[tuple[int, str, str], ...], *,
                       kept: bool = False) -> tuple[style_ledger.Ledger, Path, str]:
        """An assigned ticket with these renames. With kept, it also has a finding of a second decision that can stay."""
        return self.bindings_ticket({self.sources[0]: (source, pairs)}, kept=kept)

    def bindings_ticket(self, files: dict[str, tuple[str, tuple[tuple[int, str, str], ...]]], *,
                        kept: bool = False) -> tuple[style_ledger.Ledger, Path, str]:
        """An assigned ticket with the source and the renames of each file. With kept, the first file also has a finding
        of a second decision that can stay."""
        rule = self.rule("prefer-type-named-fields-and-bindings")
        for path, (source, _) in files.items():
            self.write(path, source)
        base = self.commit("Binding declarations before the ticket")
        ledger = self.ledger()
        issue = self.root / "bindings.md"
        _ = ledger.next_ticket_id()
        blob = self.blob(rule)
        judging = self.judging_ticket(ledger, rule, *files)
        ids: list[str] = []
        for path, (source, pairs) in files.items():
            for line, old, new in pairs:
                finding = ledger.hold(rule, path, line, source.splitlines()[line - 1], "rename", old, new, blob, judging)
                ledger.file_held(finding.finding_id, issue)
                ids.append(finding.finding_id)
        others: tuple[Path, ...] = ()
        if kept:
            ledger.set_tip(base, "main")
            others = (self.root / "kept.md",)
            path, (source, _) = next(iter(files.items()))
            stays = ledger.hold(rule, path, 1, source.splitlines()[0], "type", "u8", "u16", blob, judging)
            ledger.file_held(stays.finding_id, others[0])
            ids.append(stays.finding_id)
        ledger.ticket_drop(judging)
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", list(files), [rule],
                          proposal=str(issue), proposals=others, finding_ids=tuple(ids))
        ledger.ticket_assign("1", "main")
        self.assertEqual(ledger.ticket_base("1"), base)
        return ledger, issue, base

    def held_rows(self, database: Path) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(database)) as connection:
            return cast(list[tuple[object, ...]], connection.execute("SELECT * FROM held_findings ORDER BY finding_id").fetchall())

    def checkpointed_type_findings(self) -> tuple[style_ledger.Ledger, str, str, str]:
        """Two filed type findings; 1 holds the first and merged at a checkpoint after the initial tip."""
        rule, issue, _ = self.decision_findings()
        self.write(self.sources[2], "pub fn checkpoint() {}\n")
        checkpoint = self.commit("Build the type change")
        ledger = self.ledger()
        ledger.set_tip(checkpoint, "main")
        built, other = (ledger.hold(rule, self.sources[2], line, "value", "type", "u32", "u64", self.blob(rule),
                                    "outside") for line in (1, 2))
        for finding in (built, other):
            ledger.file_held(finding.finding_id, issue)
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/beta", [self.sources[2]], [rule],
                          proposal=str(issue), finding_ids=(built.finding_id,))
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET state='merged',checkpoint=? WHERE id='1'", (checkpoint,))
        return ledger, built.finding_id, other.finding_id, checkpoint

    def assert_refused_after_a_write_during_the_check(self, ledger: style_ledger.Ledger, finding_id: str,
                                                      update: str, parameters: tuple[str, ...], error: str) -> None:
        """Another writer runs update after the first Rust proof; the next attempt refuses and writes nothing."""
        before = self.held_rows(ledger.database)
        proof_read = cast(Callable[..., dict[str, object]], getattr(ledger, "_proof_read"))
        proofs = 0

        def read_before_another_writer_runs(operation: str, **inputs: object) -> dict[str, object]:
            nonlocal proofs
            reply = proof_read(operation, **inputs)
            if operation == "build_proof":
                proofs += 1
                if proofs == 1:
                    with closing(sqlite3.connect(ledger.database)) as connection, connection:
                        _ = connection.execute(update, parameters)
            return reply

        with (mock.patch.object(ledger, "_proof_read", read_before_another_writer_runs),
              self.assertRaisesRegex(style_ledger.LedgerError, re.escape(error))):
            _ = ledger.mark_built_at_merge((finding_id,), self.initial_tip, style_ledger.ReadByPerson("nate"))
        self.assertEqual(proofs, 1)  # The second proof refuses, so it returns no reply.
        self.assertEqual(self.held_rows(ledger.database), before)

    def judged_type_finding(self) -> tuple[style_ledger.Ledger, str, str]:
        """A filed type finding judged by the read ticket 1, which starts at the initial tip; and a later tip."""
        rule, issue, _ = self.decision_findings()
        self.write(self.sources[2], "pub fn judged() {}\n")
        judged = self.commit("Judge the finding")
        ledger = self.ledger()
        ledger.set_tip(judged, "main")
        finding = ledger.hold(rule, self.sources[2], 1, "value", "type", "u32", "u64", self.blob(rule), "outside")
        ledger.file_held(finding.finding_id, issue)
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET base=? WHERE id='1'", (self.initial_tip,))
            _ = connection.execute("UPDATE held_findings SET ticket='1' WHERE finding_id=?",
                                   (finding.finding_id,))
        return ledger, finding.finding_id, judged

    def widen_ticket(self) -> tuple[style_ledger.Ledger, Path]:
        """An approved proposal ticket 1 that builds the finding in the first source, and its ledger."""
        rule, issue, ids = self.decision_findings()
        _ = issue.write_text("---\nstatus: open\ntags: [proposal, style]\nunit: names\nplan: approved\n"
                             + f"style_rule: {rule}\nstyle_crate: crates/alpha\n"
                             + f"style_rule_blob: {self.blob(rule)}\n---\n")
        ledger = self.ledger()
        ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [self.sources[0]], [rule],
                          proposal=str(issue), finding_ids=ids[:1])
        return ledger, issue

    def widen(self, *paths: str, ticket: str = "1", reason: str = "the move needs a new file",
              by: str = "showrunner") -> tuple[int, str]:
        from scripts.style import style_plan

        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = style_plan.main(["widen", "--repo", str(self.repo), "--ticket", ticket, "--files", *paths,
                                      "--reason", reason, "--by", by])
        return result, output.getvalue()

    def widened_rows(self, ledger: style_ledger.Ledger) -> list[tuple[str, ...]]:
        with closing(sqlite3.connect(ledger.database)) as connection:
            return cast(list[tuple[str, ...]], connection.execute(
                "SELECT * FROM ticket_widened_paths ORDER BY ticket,path").fetchall())

    def commit_tip(self, ledger: style_ledger.Ledger, files: dict[str, str | None]) -> str:
        """Write each file, or remove it for None, commit on main and sync the ledger there."""
        for path, text in files.items():
            if text is None:
                (self.repo / path).unlink()
            else:
                self.write(path, text)
        tip = self.commit("Move declarations")
        ledger.set_tip(tip)
        return tip

    def hold_parent(self, ledger: style_ledger.Ledger, lines: tuple[tuple[int, str], ...], *, before: str = "Parent::old",
                    after: str = "Parent::new", kind: style_ledger.FindingKind = "rename",
                    path: str = PARENT_FILE) -> tuple[str, tuple[str, ...]]:
        """Unfiled findings in path (a.rs unless named), renames of Parent::old unless named, that a dropped read ticket
        judged at the head of main."""
        rule = self.rule("names")
        ticket = f"{4000 + len(ledger.held_findings(style_ledger.AllHeldFindings()))}"
        ledger.ticket_add(ticket, ticket_owner_id("judge"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign(ticket, "main")
        _ = ledger.ticket_base(ticket)
        findings = tuple(ledger.hold(rule, path, line, text, kind, before, after, self.blob(rule), ticket)
                         for line, text in lines)
        ledger.ticket_drop(ticket)
        return rule, tuple(finding.finding_id for finding in findings)

    def judge_parent(self, ledger: style_ledger.Ledger, lines: tuple[tuple[int, str], ...], *, before: str = "Parent::old",
                     after: str = "Parent::new", kind: style_ledger.FindingKind = "rename",
                     path: str = PARENT_FILE) -> tuple[str, tuple[str, ...]]:
        """The findings of hold_parent, filed to decision.md."""
        rule, ids = self.hold_parent(ledger, lines, before=before, after=after, kind=kind, path=path)
        for finding_id in ids:
            ledger.file_held(finding_id, self.root / "decision.md")
        return rule, ids

    def follow_approved(self, ledger: style_ledger.Ledger, finding_ids: list[str]) -> tuple[style_ledger.DeclarationOutcome, ...]:
        """The declaration step at the synced tip, with every decision approved."""
        return ledger.follow_declarations(finding_ids, ledger.synced_commit(), lambda _: True).outcomes

    def follow_statement(self, moved: dict[str, str | None]) -> style_ledger.DeclarationOutcome:
        """A filed finding on the statement `let rgba = convert(2, 16);` of fn check in a.rs, read after moved."""
        ledger = self.ledger()
        _ = self.commit_tip(ledger, {PARENT_FILE: "pub fn keep() {}\n\nfn check() {\n    let bytes = [0];\n    let rgba = convert(2, 16);\n}\n"})
        _, (finding,) = self.judge_parent(ledger, ((5, "let rgba = convert(2, 16);"),), kind="restructure")
        _ = self.commit_tip(ledger, moved)
        outcome, = self.follow_approved(ledger, [finding])
        return outcome

    def renamed_parent(self, ledger: style_ledger.Ledger) -> str:
        """A filed rename of struct Parent to Renamed in a.rs, judged at its keyword line."""
        _ = self.commit_tip(ledger, {PARENT_FILE: PARENT})
        _, (finding_id,) = self.judge_parent(ledger, ((1, "pub struct Parent {"),), before="Parent", after="Renamed")
        return finding_id

    def assert_rename_left(self, ledger: style_ledger.Ledger, finding_id: str, expected: style_ledger.DeclarationOutcome) -> None:
        """The declaration step leaves the filed rename with expected and writes nothing."""
        before = self.held_rows(ledger.database)
        left, = self.follow_approved(ledger, [finding_id])
        self.assertEqual(left, expected)
        self.assertEqual(self.held_rows(ledger.database), before)

    def built_finding(self, ledger: style_ledger.Ledger, path: str, before: str, after: str, *,
                      kind: style_ledger.FindingKind = "rename", line: int = 1) -> str:
        """A finding at path that its own dropped read ticket judged, filed to built.md and built."""
        if kind == "rename" and (self.repo / path).is_file():
            source = (self.repo / path).read_text().splitlines(keepends=True)
            for spelling in (before, after):
                if spelling not in source[line - 1]:
                    source[line - 1] = source[line - 1].rstrip("\n") + f" const _: () = {{ {spelling}(); }};\n"
            updated = "".join(source)
            if updated != (self.repo / path).read_text():
                _ = self.commit_tip(ledger, {path: updated})
        rule = self.rule("names")
        ticket = f"{25000 + len(ledger.held_findings(style_ledger.AllHeldFindings()))}"
        ledger.ticket_add(ticket, ticket_owner_id("built"), "read", "names", "/".join(path.split("/")[:2]), [path], [rule])
        ledger.ticket_assign(ticket, "main")
        _ = ledger.ticket_base(ticket)
        finding_id = ledger.hold(rule, path, line, f"built {before} to {after}", kind, before, after, self.blob(rule), ticket).finding_id
        ledger.file_held(finding_id, self.root / "built.md")
        ledger.ticket_drop(ticket)
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET state='built' WHERE finding_id=?", (finding_id,))
        return finding_id

    def trait_method_finding(self, ledger: style_ledger.Ledger, *, filed: bool = True) -> tuple[str, str]:
        """A finding on the body of Type's implementation of Trait::old."""
        source = TRAIT_METHOD
        _ = self.commit_tip(ledger, {PARENT_FILE: source})
        judge = self.judge_parent if filed else self.hold_parent
        _, (finding_id,) = judge(ledger, ((7, "7"),), kind="restructure")
        return finding_id, source

    def assert_trait_source_collision(self, owner: str) -> None:
        ledger = self.ledger()
        finding_id, source = self.trait_method_finding(ledger)
        twin = owner + " {\n    fn old(&self) -> u32 { 9 }\n}\n"
        _ = self.commit_tip(ledger, {PARENT_FILE: source + twin})
        _ = self.built_finding(ledger, PARENT_FILE, "Trait::old", "Trait::new", line=2)
        _ = self.commit_tip(ledger, {PARENT_FILE: source.replace("fn old", "fn new") + twin})
        moved, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(moved, style_ledger.DeclarationMoved)
        row = next(row for row in ledger.held_findings(style_ledger.AllHeldFindings()) if row.finding_id == finding_id)
        self.assertEqual((row.path, row.line), (PARENT_FILE, 7))

    def assert_trait_destination_collision(self, owner: str) -> None:
        ledger = self.ledger()
        finding_id, source = self.trait_method_finding(ledger)
        _ = self.built_finding(ledger, PARENT_FILE, "Trait::old", "Trait::new", line=2)
        twin = owner + " {\n    fn new(&self) -> u32 { 9 }\n}\n"
        destination = "// gained trait implementation\n" + source.replace("fn old", "fn new")
        _ = self.commit_tip(ledger, {PARENT_FILE: twin, MOVED_FILE: destination})
        moved, = self.follow_approved(ledger, [finding_id])
        self.assertIsInstance(moved, style_ledger.DeclarationMoved)
        row = next(row for row in ledger.held_findings(style_ledger.AllHeldFindings()) if row.finding_id == finding_id)
        self.assertEqual((row.path, row.line), (MOVED_FILE, 8))

    def assert_trait_destination_limit(self, case: str) -> None:
        ledger = self.ledger()
        source = TRAIT_METHOD
        renamed = source.replace("fn old", "fn new")
        _ = self.commit_tip(ledger, {PARENT_FILE: source, MOVED_FILE: renamed if case == "preexisting" else "pub fn helper() {}\n"})
        # Read after the twin was committed so the gain check has real prior evidence.
        _, (finding_id,) = self.judge_parent(ledger, ((7, "7"),), kind="restructure", before=case, after="change")
        _ = self.built_finding(ledger, PARENT_FILE, "Trait::old", "Trait::new", line=2)
        files: dict[str, str | None] = {PARENT_FILE: "pub fn helper() {}\n", MOVED_FILE: renamed}
        if case == "two files":
            files[TWIN_FILE] = renamed
        elif case == "two items":
            files[MOVED_FILE] = renamed + "\n" + renamed
        _ = self.commit_tip(ledger, files)
        before = self.held_rows(ledger.database)
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertNotIsInstance(outcome, style_ledger.DeclarationMoved)
        self.assertEqual(self.held_rows(ledger.database), before)

    def assert_trait_follow_limit(self, case: str) -> None:
        ledger = self.ledger()
        finding_id, source = self.trait_method_finding(ledger)
        built_path = "crates/beta/src/other.rs" if case == "other crate" else PARENT_FILE
        _ = self.built_finding(ledger, built_path, "Trait::old", "Trait::new")
        if case == "fork":
            _ = self.built_finding(ledger, PARENT_FILE, "Trait::old", "Trait::other")
        if case == "open build":
            ledger.ticket_add("1", ticket_owner_id("names"), "proposal", "names", "crates/alpha", [PARENT_FILE], [self.rule("names")],
                              proposal=str(self.root / "decision.md"), finding_ids=(finding_id,))
            ledger.ticket_assign("1", "main")
        _ = self.commit_tip(ledger, {PARENT_FILE: source.replace("fn old", "fn new")})
        before = self.held_rows(ledger.database)
        answers = iter((True,))
        def approved(path: Path) -> bool:
            if case == "unapproved":
                return path != self.root / "built.md"
            return next(answers, False) if case == "lost approval" and path == self.root / "built.md" else True
        outcome, = ledger.follow_declarations([finding_id], ledger.synced_commit(), approved).outcomes
        self.assertNotIsInstance(outcome, style_ledger.DeclarationMoved)
        self.assertEqual(self.held_rows(ledger.database), before)
        if case == "open build":
            ledger.ticket_drop("1")

    def assert_changed_trait_membership_is_left(self, before_header: str, after_header: str) -> None:
        ledger = self.ledger()
        body = " {\n    fn old(&self) -> u32 {\n        7\n    }\n}\n"
        _ = self.commit_tip(ledger, {PARENT_FILE: before_header + body})
        _, (finding_id,) = self.judge_parent(ledger, ((3, "7"),), kind="restructure")
        _ = self.built_finding(ledger, PARENT_FILE, "Trait::old", "Trait::new")
        _ = self.commit_tip(ledger, {PARENT_FILE: after_header + body.replace("fn old", "fn new")})
        before = self.held_rows(ledger.database)
        outcome, = self.follow_approved(ledger, [finding_id])
        self.assertNotIsInstance(outcome, style_ledger.DeclarationMoved)
        self.assertEqual(self.held_rows(ledger.database), before)

    def restructured_parent(self, ledger: style_ledger.Ledger) -> str:
        """A filed restructure finding on the field line of struct Parent in a.rs."""
        _ = self.commit_tip(ledger, {PARENT_FILE: PARENT})
        _, (finding_id,) = self.judge_parent(ledger, ((2, "old: u32,"),), kind="restructure")
        return finding_id

    def renamed_binding(self, ledger: style_ledger.Ledger, built_path: str, before: str, after: str) -> str:
        """A filed rename of the binding ws in fn old, a built rename of fn old at built_path, and a tip that renames
        only the fn. The step follows the finding to fn new."""
        from scripts.style import declarations

        function = "pub fn old() {\n    let ws = 1;\n}\n"
        _ = self.commit_tip(ledger, {PARENT_FILE: function, MOVED_FILE: "pub fn caller() {\n    crate::a::old();\n}\n"})
        _, (finding_id,) = self.judge_parent(ledger, ((2, "let ws = 1;"),), before="ws", after="workspace")
        _ = self.built_finding(ledger, built_path, before, after)
        _ = self.commit_tip(ledger, {PARENT_FILE: function.replace("fn old", "fn new"),
                                     MOVED_FILE: "pub fn caller() {\n    crate::a::new();\n}\n"})
        filed = ledger.held_findings(style_ledger.HeldFindingsInState("filed"))[0]
        moved, = self.follow_approved(ledger, [finding_id])
        self.assertEqual(moved, style_ledger.DeclarationMoved(
            filed, declarations.Declaration("fn", "new", declarations.ModuleItem()), PARENT_FILE, 2))
        return finding_id

    def assert_gone_from_file(self, ledger: style_ledger.Ledger, finding_id: str, approved: Callable[[Path], bool]) -> None:
        """The declaration step leaves the filed finding on struct Parent gone from its file and writes nothing."""
        from scripts.style import declarations

        filed = ledger.held_findings(style_ledger.HeldFindingsInState("filed"))[0]
        before = self.held_rows(ledger.database)
        left, = ledger.follow_declarations([finding_id], ledger.synced_commit(), approved).outcomes
        self.assertEqual(left, style_ledger.DeclarationGoneFromFile(
            filed, declarations.Declaration("struct", "Parent", declarations.ModuleItem())))
        self.assertEqual(self.held_rows(ledger.database), before)

    def assert_left(self, ledger: style_ledger.Ledger, finding_id: str, declaration: declarations.Declaration) -> None:
        """The declaration step leaves the filed finding gone from its file at declaration and writes nothing."""
        filed = next(finding for finding in ledger.held_findings(style_ledger.AllHeldFindings()) if finding.finding_id == finding_id)
        self.assert_rename_left(ledger, finding_id, style_ledger.DeclarationGoneFromFile(filed, declaration))

    def restructured_method(self, ledger: style_ledger.Ledger) -> str:
        """A filed restructure finding in the body of fn new in impl Parent in a.rs, and fn new in impl Other in b.rs."""
        _ = self.commit_tip(ledger, {PARENT_FILE: "pub struct Parent;\n\nimpl Parent {\n    pub fn new(seed: u32) -> u32 {\n        seed\n    }\n}\n",
                                     MOVED_FILE: "pub struct Other;\n\nimpl Other {\n    pub fn new() {}\n}\n"})
        _, (finding_id,) = self.judge_parent(ledger, ((5, "seed"),), kind="restructure")
        return finding_id

    def renamed_method(self, ledger: style_ledger.Ledger, method: str) -> tuple[str, style_ledger.HeldFinding]:
        """A filed rename of Parent::old to Parent::new at fn old in impl Parent, a built rename of Parent to Renamed,
        and a tip that renames Parent and gives its method the name method."""
        _ = self.commit_tip(ledger, {PARENT_FILE: "pub struct Parent;\n\nimpl Parent {\n    pub fn old() {}\n}\n"})
        _, (finding_id,) = self.judge_parent(ledger, ((4, "pub fn old() {}"),))
        _ = self.built_finding(ledger, PARENT_FILE, "Parent", "Renamed")
        _ = self.commit_tip(ledger, {PARENT_FILE: f"pub struct Renamed;\n\nimpl Renamed {{\n    pub fn {method}() {{}}\n}}\n"})
        filed = next(finding for finding in ledger.held_findings(style_ledger.AllHeldFindings()) if finding.finding_id == finding_id)
        return finding_id, filed

    def assert_method_rename_built_in_place(self, ledger: style_ledger.Ledger, finding_id: str) -> None:
        """The step builds the filed rename of Parent::old to Parent::new at fn new in impl Parent in a.rs."""
        from scripts.style import declarations

        filed = next(finding for finding in ledger.held_findings(style_ledger.AllHeldFindings()) if finding.finding_id == finding_id)
        renamed, = self.follow_approved(ledger, [finding_id])
        self.assertEqual(renamed, style_ledger.DeclarationRenamed(
            filed, declarations.Declaration("fn", "old", declarations.ImplOrTraitItem("Parent")),
            declarations.Declaration("fn", "new", declarations.ImplOrTraitItem("Parent")), PARENT_FILE, 4))

    def structure_module(self) -> tuple[str, str, str, str]:
        path = "crates/alpha/src/theme/colors.rs"
        sibling = "crates/alpha/src/theme/mod.rs"
        parent = "crates/alpha/src/theme.rs"
        for source in (path, sibling, parent, "crates/alpha/src/unrelated/item.rs"):
            self.write(source, "pub fn value() {}\n")
        return path, sibling, parent, self.commit("Add module inputs")

    def insert_legacy_structure_judgment(self, rule: str, path: str, commit: str, verdict: str = "clean") -> None:
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as connection:
            _ = connection.execute(
                'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at) '
                + 'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (rule, self.blob(rule), "crate", self.git("rev-parse", f"{commit}:crates/alpha"),
                 path, commit, verdict, "", "outside", "legacy-worker", "2026-10-16T00:00:00+00:00"),
            )
            connection.commit()

    def comment_scope_rules(self) -> tuple[str, str, str, str, str]:
        """A modules rule at file, module and crate scope, a names rule, and the module file they share a crate with."""
        file_rule = self.rule("file-layout", "tier: C\nfamily: modules\ninput_scope: file\n")
        module_rule = self.rule("structure", "tier: D\nfamily: modules\n")
        crate_rule = self.rule("crate-layout", "tier: C\nfamily: modules\ninput_scope: crate\n")
        names_rule = self.rule("naming", "tier: C\nfamily: names\ninput_scope: file\n")
        path, _, _, base = self.structure_module()
        self.set_tip(base)
        for rule, judged in ((file_rule, self.sources[0]), (module_rule, path), (crate_rule, self.sources[0]), (names_rule, self.sources[0])):
            self.record(rule, judged, base)
        return file_rule, module_rule, crate_rule, names_rule, path

    def comment_only_change(self, relative: str) -> None:
        content = (self.repo / relative).read_text()
        self.write(relative, "// A note.\n/// Returns the value.\n" + content.replace("{ 1 }", "{\n    // One.\n    1\n}"))

    def judge_while_loading_rules(self, changes: int) -> tuple[style_ledger.Ledger, str, mock.MagicMock]:
        """A 1 ticket ready to checkpoint, and a catalog load whose first changes calls record a newer verdict for it."""
        rule = self.rule("read")
        path = self.sources[0]
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
        ledger.ticket_assign("1", "main")
        _ = ledger.ticket_base("1")
        self.record(rule, path, self.initial_tip, "fixed", ticket="1")
        self.write(path, "pub fn renamed() -> u32 { 1 }\n")
        checkpoint = self.commit("Ticket checkpoint")
        original = rules.load_rules
        loads: list[Path | None] = []

        def load(repo: Path | None, *, catalog: dict[str, object] | None = None) -> tuple[rules.Rule, ...]:
            # The checkpoint loads the catalog once per attempt, after it reads and before it locks.
            loads.append(repo)
            if len(loads) <= changes:
                with closing(sqlite3.connect(ledger.database)) as connection, connection:
                    _ = connection.execute(
                        'INSERT INTO judgments(rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,worker,recorded_at,declared_scope) '
                        + 'SELECT rule,rule_blob,input_scope,input_fingerprint,path,"commit",verdict,verdict_detail,ticket,?,?,declared_scope '
                        + "FROM judgments WHERE ticket='1' LIMIT 1",
                        (f"worker-{len(loads)}", datetime.now(timezone.utc).isoformat()))
            return original(repo, catalog=catalog)

        return ledger, checkpoint, self.enterContext(mock.patch.object(rules, "load_rules", side_effect=load))

    def removed_ticket(self) -> tuple[style_ledger.Ledger, str, str]:
        """An assigned 1 read ticket on the first two sources under a crate-scope rule, started at the initial tip."""
        rule = self.rule("read", "tier: C\nfamily: names\ninput_scope: crate\n")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha", list(self.sources[:2]), [rule])
        ledger.ticket_assign("1", "main")
        return ledger, rule, ledger.ticket_base("1")

    def record_removed(self, ledger: style_ledger.Ledger, rule: str, path: str, commit: str, ticket: str = "1") -> None:
        ledger.record(rule, path, commit, self.blob(rule), "removed", ticket=ticket, worker="test-worker")

    def cell_rows(self, ledger: style_ledger.Ledger, path: str) -> list[tuple[str, str]]:
        with closing(sqlite3.connect(ledger.database)) as connection:
            return cast(list[tuple[str, str]], connection.execute(
                'SELECT "commit",verdict FROM judgments WHERE path=? ORDER BY id', (path,)).fetchall())

    def removed_by_another_ticket(self) -> tuple[style_ledger.Ledger, str, str, str]:
        """1 judges both sources at the initial tip; 8001 deletes the second source, and the file comes back."""
        ledger, rule, _ = self.removed_ticket()
        kept, path = self.sources[:2]
        for source in (kept, path):
            self.record(rule, source, self.initial_tip, ticket="1")
        ledger.ticket_add("8001", ticket_owner_id("other-names"), "read", "names", "crates/alpha", [path], [rule])
        with legacy_overlapping_tickets():
            ledger.ticket_assign("8001", "main")
        _ = ledger.ticket_base("8001")
        original = (self.repo / path).read_text()
        (self.repo / path).unlink()
        self.record_removed(ledger, rule, path, self.commit("Another ticket deletes the file"), ticket="8001")
        self.write(path, original)
        return ledger, rule, path, self.commit("The file comes back")

    def held_reservation(self, ticket: str) -> Path:
        """Create phase 7 with reservation r1 held for the ticket merge."""
        binary = self.root / "bin"
        binary.mkdir()
        berth = binary / "cargo-berth"
        _ = berth.write_text(RELEASE_BERTH.replace("__PYTHON__", sys.executable))
        berth.chmod(0o755)
        name = "style-fixture.2026-12-13.07:42:23"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "PATH": str(binary) + os.pathsep + os.environ.get("PATH", ""),
            "LEDGER_BERTH_LOG": str(self.root / "berth.log"), "LEDGER_BOARD": str(self.root / "board.json"),
            "LEDGER_BERTH_NAME": name})))
        session = self.root / "unit run"
        phase = session / "phases/7"
        phase.mkdir(parents=True)
        _ = (phase / work_name.WORK_NAME_FILE).write_text(name + "\n", encoding="utf-8")
        _ = (phase / "delegated_phase_reservation_state.json").write_text(json.dumps({
            "kind": "checkpoint_committed_awaiting_release_confirmation",
            "checkpoint_release_confirmation_pending": {
                "reservation_id": "r1", "coordination_run_id": "c1", "phase": "7", "phase_start_head": self.initial_tip,
                "checkpoint_commit": self.initial_tip, "held_for_ticket": ticket, "worktree": str(self.repo)}}))
        return session

    def berth_calls(self) -> list[list[str]]:
        log = self.root / "berth.log"
        return [cast(list[str], json.loads(line)) for line in log.read_text().splitlines()] if log.exists() else []

    def assigned_structure_ticket(self, ticket: str) -> None:
        rule = self.rule(f"structure-{ticket}", "tier: D\nfamily: modules\n")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip, "main")
        ledger.ticket_add(ticket, ticket_owner_id("modules"), "structure", "modules", "crates/alpha", [], [rule])
        ledger.ticket_assign(ticket, "main")
        self.record(rule, "crates/alpha", self.initial_tip, "waived", detail="accepted", ticket=ticket)

    def checkpointed_structure_ticket(self, ticket: str, *reservation: str) -> None:
        self.assigned_structure_ticket(ticket)
        _ = self.cli("ticket", "checkpoint", "--id", ticket, "--commit", "HEAD", *reservation)

    def ticket_row(self, ticket: str) -> tuple[str, str, str]:
        with closing(sqlite3.connect(style_ledger.ledger_location(self.repo).database)) as connection:
            return cast(tuple[str, str, str], connection.execute(
                "SELECT state,reservation_session_dir,reservation_phase FROM tickets WHERE id=?", (ticket,)).fetchone())

    def yield_proposal(self, kept: tuple[str, str, str, str], freed: tuple[str, str, str, str],
                       files: dict[str, str] | None = None, *,
                       companions: tuple[tuple[str, str, str, str], ...] = ()) -> tuple[str, str, Path]:
        """Add an assigned proposal ticket 7001 with one finding at each (path, kind, before, after), at a tip
        that adds files; return the kept finding, the finding to yield and the decision."""
        rule = self.rule("decision")
        for path, text in (files or {}).items():
            self.write(path, text)
        self.set_tip(self.commit("Write the yield files") if files else self.initial_tip)
        ledger = self.ledger()
        issue = self.root / "issues/decision.md"
        identities: list[str] = []
        for line, (path, kind, before, after) in enumerate((kept, freed, *companions), 1):
            finding = ledger.hold(rule, path, line, "change", cast(style_ledger.FindingKind, kind), before, after,
                                  self.blob(rule), "outside")
            ledger.file_held(finding.finding_id, issue)
            identities.append(finding.finding_id)
        paths = sorted({path for path, _, _, _ in (kept, freed, *companions)})
        ledger.ticket_add("7001", ticket_owner_id("proposal"), "proposal", "names", "crates/alpha", paths,
                          [rule], proposal=str(issue), finding_ids=tuple(identities))
        ledger.ticket_assign("7001", "main")
        return identities[0], identities[1], issue

    yield_files: dict[str, str] = {
        "crates/alpha/src/a.rs": "pub fn alpha() {}\n",
        "crates/alpha/src/b.rs": "pub fn beta() {}\n",
        "crates/alpha/src/c.rs": "pub const BAR: char = '\\u{2580}';\npub const TAB: u8 = b'\\x7f';\n",
        "crates/alpha/src/other.rs": "#[cfg(test)]\nmod tests {\n    use super::*;\n    use std::collections::*;\n}\n",
    }

    kept_rename: tuple[str, str, str, str] = ("crates/alpha/src/a.rs", "rename", "Alpha", "Rename src/a.rs to src/first.rs")

    freed_rename: tuple[str, str, str, str] = ("crates/alpha/src/b.rs", "rename", "Beta", "Rename src/b.rs to src/second.rs")

