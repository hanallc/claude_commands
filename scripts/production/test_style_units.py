"""The style units table reads ticket work, dated builds and approved work left."""
from __future__ import annotations

from scripts.agents import remote

import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stderr
from datetime import UTC, datetime
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from zoneinfo import ZoneInfo


from scripts.lint.memory_test_support import copy_config_fixture, write_config_fixture
from scripts.production import live_units
from scripts.production import proposal_issue
from scripts.production.issues import frontmatter
from scripts.production import style_units
from scripts.style import style_ledger, style_config, style_reader
from scripts.style.ledger_test_support import write_style_units
from scripts.production import unit_lookup
from scripts.herdr.herdr import HerdrPlace
from scripts.direct import plan_history
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, isolated_staff_file, private_publication_peer, unit_membership
from scripts.herdr.missing_binary import MISSING_HERDR_BIN


NOW = datetime(2026, 10, 28, 12, tzinfo=UTC)
ZONE = ZoneInfo("America/New_York")
RULE = "global:rust/comments-name-code-constructs.md"


def live_unit(name: str, session: str = "") -> live_units.LiveUnit:
    if not session:
        return live_units.LiveUnit(name, None)
    claude = unit_lookup.LiveClaude(session, session + "-id", "test.sock", 1)
    marked = unit_lookup.LabeledSession(name, claude, HerdrPlace("test", "w1:p1"))
    return live_units.LiveUnit(name, marked, status="idle")


class StyleUnitsTests(unittest.TestCase):
    root: Path = Path()
    database: Path = Path()
    doc: Path = Path()
    owners: dict[str, staff.StaffRow] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        config = self.root / "table-conf"
        _ = copy_config_fixture(Path(__file__).resolve().parents[2] / "config", config)
        _ = write_config_fixture(config / "production.conf", "units_table_columns=170\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config)})))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        self.database = self.root / "ledger.sqlite"
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = self.enterContext(private_publication_peer(self.root))
        self.enterContext(patch.dict(os.environ, {"HERDR_BIN": MISSING_HERDR_BIN}))
        self.doc = self.root / "style-production.md"
        _ = self.doc.write_text("# Production\n- **Merge branch:** main\n")
        write_style_units(self.doc)
        owner = fixture_member("showrunner", name="style-owner", doc=staff.LiveDoc(remote.local_machine(), self.doc))
        self.owners = {name: fixture_member("unit", name=name, parent=owner.id)
                       for name in ("names", "types")}

        with closing(sqlite3.connect(self.database)) as connection:
            _ = connection.executescript("""
                CREATE TABLE tickets (
                    id TEXT PRIMARY KEY, unit TEXT, kind TEXT, family TEXT, rule TEXT, crate TEXT,
                    files TEXT, sites TEXT, rules TEXT, finding_ids TEXT, state TEXT, created_at TEXT, updated_at TEXT
                );
                CREATE TABLE held_findings (
                    finding_id INTEGER PRIMARY KEY, proposal TEXT, state TEXT, build_ticket TEXT,
                    built_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE rule_texts (blob TEXT PRIMARY KEY, text BLOB NOT NULL);
                CREATE TABLE refill_results (
                    unit TEXT PRIMARY KEY, at TEXT NOT NULL, outcome TEXT NOT NULL,
                    split_at TEXT NOT NULL DEFAULT '', ready INTEGER NOT NULL DEFAULT 0,
                    changed INTEGER NOT NULL DEFAULT 0, structure INTEGER NOT NULL DEFAULT 0,
                    other INTEGER NOT NULL DEFAULT 0
                );
            """)

    def ticket(self, *, unit: str = "names", number: str = "42", kind: str = "proposal",
               rule: str = RULE, rules: tuple[str, ...] = (), count: int = 2, state: str = "assigned",
               created_at: str = "2026-10-27T10:00:00+00:00", family: str = "names") -> str:
        ticket_id = number
        holder = self.owners[unit]
        items = list(range(count))
        with closing(sqlite3.connect(self.database)) as connection, connection:
            _ = connection.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                ticket_id, str(holder.id), kind, family, rule, "cargo-liner", json.dumps(items), json.dumps(items),
                json.dumps(rules), json.dumps(items), state, created_at, "2026-10-28T11:59:00+00:00",
            ))
        return ticket_id

    def decision(self, name: str, unit: str, answer: str = "approved") -> Path:
        path = self.root / (name + ".md")
        family = unit.split("-")[-1]
        with closing(sqlite3.connect(self.database)) as connection, connection:
            _ = connection.execute("INSERT OR IGNORE INTO rule_texts VALUES (?,?)",
                                   (family, f"---\nfamily: {family}\n---\n".encode()))
        unit = unit_membership("style", unit).id
        fields = {"approved": f"unit: {unit}\nplan: approved\n", "unanswered": "",
                  "declined": f"unit: {unit}\nplan: approved\nstyle_answer: declined\n"}
        _ = path.write_text(f"---\nstatus: open\nstyle_rule_blob: {family}\n" + fields[answer] + "---\n", encoding="utf-8")
        return path

    def findings(self, proposal: Path, state: str, count: int = 1, *, ticket: str = "",
                 built_at: str = "", updated_at: str = "2026-10-28T11:59:00+00:00") -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            _ = connection.executemany(
                "INSERT INTO held_findings(proposal,state,build_ticket,built_at,updated_at) VALUES (?,?,?,?,?)",
                [(str(proposal), state, ticket, built_at, updated_at)] * count,
            )

    def refill(self, unit: str = "names", *, split_at: str = "2026-10-28T11:30:00+00:00",
               outcome: str = "waiting for structure: cargo-liner") -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            _ = connection.execute("INSERT INTO refill_results VALUES (?,?,?,?,?,?,?,?)", (
                unit, "2026-10-28T13:45:00+00:00", outcome, split_at, 1234, 20, 30, 16,
            ))

    def render(self, units: list[live_units.LiveUnit] | None = None,
               records: dict[str, object] | None = None) -> str:
        selected = [live_unit("names", "names")] if units is None else units
        return style_units.table(selected, {} if records is None else records, doc=self.doc, now=NOW, zone=ZONE,
                                 ledger_paths={unit.unit: self.database for unit in selected})

    def test_a_missing_ticket_extension_keeps_the_rows_and_names_the_install_command(self) -> None:
        with (patch.object(style_reader, "TicketWriter", side_effect=style_reader.ReaderError("no ticket extension")),
              redirect_stderr(io.StringIO()) as errors):
            output = self.render([live_unit("names"), live_unit("types")])
        for unit in ("names", "types"):
            self.assertIn(f"| {unit} |", output)
        self.assertIn("no ticket extension. Run scripts/install-cargo-style.sh in cargo-liner.", errors.getvalue())

    def test_a_failed_ledger_read_shows_unavailable_and_never_zero_or_idle(self) -> None:
        with (patch.object(style_reader, "TicketWriter", side_effect=style_reader.ReaderError("no ticket extension")),
              redirect_stderr(io.StringIO()) as errors):
            idle = self.render([live_unit("names")])
            working = self.render_open_step("test")
        self.assertEqual(idle.splitlines()[2],
                         "| names | exited | unavailable | unavailable | unavailable | unavailable | unavailable |")
        self.assertIn("| names | idle | unavailable | testing | unavailable | unavailable | unavailable |", working)
        for output in (idle, working):
            self.assertEqual(output.splitlines()[-1], "All families: unavailable")
        self.assertIn("no ticket extension", errors.getvalue())

    def test_an_error_in_one_ledger_read_keeps_the_rows_of_the_other_ledgers(self) -> None:
        _ = self.ticket(unit="types")
        broken = self.root.resolve() / "broken.sqlite"
        with closing(sqlite3.connect(self.database)) as source, closing(sqlite3.connect(broken)) as copy:
            source.backup(copy)
        write = style_reader.TicketWriter.write
        for error in (sqlite3.DatabaseError("database disk image is malformed"),
                      style_reader.ReaderError("cargo style ticket decide-shared returned no result")):
            def fail_for_broken(writer: style_reader.TicketWriter, action: str,
                                request: dict[str, object] | tuple[str, ...], error: Exception = error) -> dict[str, object]:
                opened = cast(tuple[int, str, str], writer.connection.execute("PRAGMA database_list").fetchone())
                if opened[2] == str(broken):
                    raise error
                return write(writer, action, request)

            with (self.subTest(error=type(error).__name__),
                  patch.object(style_reader.TicketWriter, "write", fail_for_broken),
                  redirect_stderr(io.StringIO()) as errors):
                output = style_units.table([live_unit("names"), live_unit("types")], {}, doc=self.doc, now=NOW, zone=ZONE,
                                           ledger_paths={"names": broken, "types": self.database})
                self.assertEqual(output.splitlines()[2:4], [
                    "| names | exited | unavailable | unavailable | unavailable | unavailable | unavailable |",
                    "| types | exited | #42 · comments-name-code-constructs · cargo-liner · 2 findings | starting 2 findings | 0 | 0 | 0 |",
                ])
                self.assertEqual(output.splitlines()[-1], "All families: unavailable")
                self.assertIn(f"{broken}: {error}", errors.getvalue())

    def test_a_unit_without_a_ledger_path_shows_idle_and_keeps_the_total(self) -> None:
        output = style_units.table([live_unit("names"), live_unit("types")], {}, doc=self.doc, now=NOW, zone=ZONE,
                                   ledger_paths={"names": self.database})
        self.assertEqual(output.splitlines()[2:4], [
            "| names | exited | idle | idle | 0 | 0 | 0 |",
            "| types | exited | idle | idle | 0 | 0 | 0 |",
        ])
        self.assertEqual(output.splitlines()[-1], "All families: 0 findings built · 0 approved findings left · "
                         + "0 built in the last 24 h · no ETA: nothing built in 24 h")

    def test_same_named_unit_in_another_production_keeps_its_own_ticket(self) -> None:
        _ = self.ticket(number="14")
        other_doc = self.root / "other-production.md"
        _ = other_doc.write_text(self.doc.read_text())
        other = fixture_member("showrunner", name="other-style", doc=staff.LiveDoc(remote.local_machine(), other_doc))
        unit = fixture_member("unit", name="names", parent=other.id)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            _ = connection.execute("INSERT INTO tickets SELECT '15',?,kind,family,rule,crate,files,sites,rules,finding_ids,state,created_at,updated_at "
                + "FROM tickets WHERE id='14'", (str(unit.id),))
        output = self.render()
        self.assertIn("#14 ·", output)
        self.assertNotIn("#15 ·", output)
        other_output = style_units.table([live_unit("names")], {}, doc=other_doc,
            ledger_paths={"names": self.database}, now=NOW, zone=ZONE)
        self.assertIn("#15 ·", other_output)
        self.assertNotIn("#14 ·", other_output)

    def test_fixed_ticket_owner_survives_a_clear_and_a_unit_rename(self) -> None:
        _ = self.ticket(number="14")
        row = self.owners["names"]
        _ = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("table-cleared")))
        _ = staff.rename(row.id, "sample-style-names")
        _ = self.doc.write_text(self.doc.read_text().replace("| names |", "| sample-style-names |"))
        before = self.database.read_bytes()

        output = self.render([live_unit("sample-style-names")])

        self.assertIn("#14 · comments-name-code-constructs", output)
        self.assertNotIn(str(row.id), output)
        self.assertEqual(self.database.read_bytes(), before)

    def test_every_ticket_kind_uses_its_own_count_and_singular(self) -> None:
        for kind, noun in (("proposal", "finding"), ("listed", "site"), ("read", "file"), ("structure", "file")):
            for count in (1, 2):
                with self.subTest(kind=kind, count=count):
                    with closing(sqlite3.connect(self.database)) as connection, connection:
                        _ = connection.execute("DELETE FROM tickets")
                    _ = self.ticket(kind=kind, count=count)
                    expected = f"#42 · comments-name-code-constructs · cargo-liner · {count} {noun}{'' if count == 1 else 's'}"
                    self.assertIn(f"| names | idle | {expected} |", self.render())

    def test_ticket_count_comes_from_the_payload_for_its_kind(self) -> None:
        for kind, noun, expected in (("proposal", "findings", 3), ("listed", "sites", 2), ("read", "file", 1),
                                     ("structure", "file", 1)):
            with self.subTest(kind=kind):
                ticket = style_units.Ticket("104", str(self.owners["names"].id), kind, RULE, "cargo-liner",
                                            '["file.rs"]', '[{}, {}]', "[]", '["a", "b", "c"]', "assigned")
                self.assertEqual(style_units.ticket_cell(ticket),
                                 f"#104 · comments-name-code-constructs · cargo-liner · {expected} {noun}")

    def test_empty_rule_uses_the_first_rule_stem_and_the_extra_rule_count(self) -> None:
        for rules, expected in (((RULE,), "comments-name-code-constructs"),
                                ((RULE, "local:rust/one.md", "global:rust/two.md"), "comments-name-code-constructs+2")):
            with self.subTest(rules=rules):
                ticket = style_units.Ticket("8", str(self.owners["names"].id), "read", "", "cargo-liner", '["a"]', "[]",
                                            json.dumps(rules), "[]", "assigned")
                self.assertEqual(style_units.ticket_cell(ticket), f"#8 · {expected} · cargo-liner · 1 file")
        ticket = style_units.Ticket("9", str(self.owners["names"].id), "read", RULE, "cargo-liner", '["a"]', "[]",
                                    '["global:rust/ignored.md"]', "[]", "assigned")
        self.assertIn("· comments-name-code-constructs ·", style_units.ticket_cell(ticket))

    def test_oldest_open_ticket_wins_and_closed_or_other_unit_tickets_do_not(self) -> None:
        _ = self.ticket(number="1", state="merged", created_at="2020-01-01")
        _ = self.ticket(number="2", state="dropped", created_at="2020-01-02")
        _ = self.ticket(number="3", state="queued", created_at="2020-01-03")
        _ = self.ticket(unit="types", number="4", created_at="2020-01-04")
        _ = self.ticket(number="6", created_at="2026-10-28")
        _ = self.ticket(number="5", state="checkpointed", created_at="2026-10-27")
        self.assertIn("| names | idle | #5 ·", self.render())
        self.assertIn("| waiting for the showrunner to merge |", self.render())

    def render_open_step(self, kind: str, text: str = "", *, eta: str = "") -> str:
        run = self.root / "open.jsonl"
        events = [{"event_type": "phase_started"},
                  {"event_type": "pass_started", "pass_instance_id": "p", "pass_kind": kind,
                   "pass_activity": text}]
        _ = run.write_text("\n".join(json.dumps(event) for event in events) + "\n")
        record: dict[str, object] = {"plan": str(self.root / "plan.md"), "current": {"eta": {"time": eta}}}
        with patch.object(plan_history, "plan_runs", return_value=[run]):
            return self.render(records={"names": record})

    def test_style_table_reads_pause_status_from_staff_for_live_and_gone_units(self) -> None:
        rows = [live_unit("names", "names"), live_unit("types")]
        from scripts.production import session_staff
        first = rows[0].session
        assert first is not None
        every = unit_lookup.LabeledProductions({"style-owner": {"names": first}},
                                              {"style-owner": ("names", "types")})
        for member in self.owners.values():
            _ = staff.set_worktree(member.id, staff.PresentWorktree("natedev", self.root / member.name), expected=member.worktree)

        def render_status() -> str:
            with patch.object(unit_lookup, "member_sources", return_value=session_staff.MemberSources(())):
                return self.render(live_units.units_in("style-owner", every))

        initial = render_status()
        self.assertIn("| names | idle | idle |", initial)
        self.assertIn("| types | exited | idle |", initial)
        _ = staff.pause(self.owners["types"].id, "review the change")
        paused = render_status()
        self.assertIn("| names | idle | idle |", paused)
        self.assertIn("| types | paused | idle |", paused)
        _ = staff.resume(self.owners["types"].id)
        self.assertEqual(render_status(), initial)
        for name, expected in (("names", "idle"), ("types", "exited")):
            with self.subTest(exited=name):
                _ = staff.exit(self.owners[name].id, "stop the unit")
                self.assertIn(f"| {name} | {expected} | idle |", render_status())
                _ = staff.resume(self.owners[name].id)
                self.assertEqual(render_status(), initial)
        member = staff.by_id(self.owners["names"].id)
        assert member is not None
        _ = staff.set_worktree(member.id, staff.PresentWorktree("mac", self.root), expected=member.worktree)
        remote_output = render_status()
        self.assertIn("| Unit | Status | Machine | Ticket |", remote_output)
        self.assertIn("| names | idle | mac | idle |", remote_output)
        self.assertIn("| types | exited | natedev | idle |", remote_output)
        self.assertNotIn("Machine", initial)

    def test_headers_name_the_eta_and_finding_counts(self) -> None:
        for machine in ("natedev", "mac"):
            with self.subTest(machine=machine):
                units = [live_unit("names", "names")._replace(machine="natedev"),
                         live_unit("types")._replace(machine=machine)]
                column = " Machine |" if machine == "mac" else ""
                separator = " --- |" if machine == "mac" else ""
                rendered = self.render(units)
                self.assertEqual(rendered.splitlines()[:2], [
                    f"| Unit | Status |{column} Ticket | Step | Findings built | Last 24 h | Findings left |",
                    f"| --- | --- |{separator} --- | --- | ---: | ---: | ---: |",
                ])
                self.assertNotIn("Progress:", rendered)

    def test_idle_without_a_refill_uses_idle_in_ticket_and_step(self) -> None:
        self.assertEqual(self.render().splitlines()[2], "| names | idle | idle | idle | 0 | 0 | 0 |")

    def test_idle_step_shows_the_whole_refill_outcome_once_and_ticket_keeps_its_time(self) -> None:
        config = self.root / "table-conf/production.conf"
        _ = write_config_fixture(config, "units_table_columns=1000\n")
        outcomes = (
            "waiting for structure: cargo-liner",
            "waiting for sync: listed tui_pane names: main touched crates/tui_pane/src/a.rs, crates/tui_pane/Cargo.toml",
        )
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                with closing(sqlite3.connect(self.database)) as connection, connection:
                    _ = connection.execute("DELETE FROM refill_results")
                self.refill(split_at="", outcome=outcome)
                row = self.render().splitlines()[2]
                self.assertEqual(row, f"| names | idle | idle (09:45) | idle — {outcome} | 0 | 0 | 0 |")
                self.assertEqual(row.count(outcome), 1)

    def test_built_and_recent_counts_have_separate_cells(self) -> None:
        decision = self.decision("names", "names")
        self.findings(decision, "built", 56, built_at="2026-10-28T11:00:00+00:00")
        self.findings(decision, "built", 1178, built_at="2026-10-20T11:00:00+00:00")
        self.assertEqual(self.render().splitlines()[2], "| names | idle | idle | idle | 1,234 | 56 | 0 |")

    def test_writing_step_uses_the_ticket_count_and_noun(self) -> None:
        for kind, noun in (("proposal", "finding"), ("listed", "site"), ("read", "file"), ("structure", "file")):
            for count in (1, 17):
                with self.subTest(kind=kind, count=count):
                    with closing(sqlite3.connect(self.database)) as connection, connection:
                        _ = connection.execute("DELETE FROM tickets")
                    _ = self.ticket(kind=kind, count=count)
                    self.assertIn(f"| writing {count} {noun}{'' if count == 1 else 's'} |",
                                  self.render_open_step("impl"))

    def test_writing_step_without_a_ticket_says_writing(self) -> None:
        self.assertIn("| idle | writing |", self.render_open_step("impl", "impl"))

    def test_assigned_ticket_without_an_open_step_starts_its_count_and_noun(self) -> None:
        for kind, noun in (("proposal", "findings"), ("listed", "sites"), ("read", "files")):
            with self.subTest(kind=kind):
                with closing(sqlite3.connect(self.database)) as connection, connection:
                    _ = connection.execute("DELETE FROM tickets")
                _ = self.ticket(kind=kind, count=17)
                self.assertIn(f"| starting 17 {noun} |", self.render())

    def test_testing_step_says_testing(self) -> None:
        self.assertIn("| testing |", self.render_open_step("test"))

    def test_reviewing_step_says_reviewing(self) -> None:
        self.assertIn("| reviewing |", self.render_open_step("review"))

    def test_fixing_step_says_fixing_review_findings(self) -> None:
        self.assertIn("| fixing review findings |", self.render_open_step("fix"))

    def test_specific_step_activity_names_the_host_or_action(self) -> None:
        for kind, activity in (("test", "testing on the Mac"), ("fix", "repairing a merge conflict")):
            with self.subTest(kind=kind):
                self.assertIn(f"| {activity} |", self.render_open_step(kind, activity))

    def test_step_uses_the_newest_open_activity_then_returns_to_the_open_pass(self) -> None:
        old = self.root / "old.jsonl"
        newest = self.root / "new.jsonl"
        _ = old.write_text(json.dumps({"event_type": "activity_started", "activity_label": "Old"}) + "\n")
        events: list[dict[str, str]] = [
            {"event_type": "phase_started"},
            {"event_type": "pass_started", "pass_instance_id": "p", "pass_kind": "impl"},
            {"event_type": "activity_started", "activity_instance_id": "a", "activity_label": "Verification",
             "activity_text": "checking the table on the Mac"},
        ]
        _ = newest.write_text("\n".join(json.dumps(event) for event in events) + "\n")
        record: dict[str, object] = {"plan": str(self.root / "plan.md")}
        with patch.object(plan_history, "plan_runs", return_value=[old, newest]):
            self.assertIn("| checking the table on the Mac |", self.render(records={"names": record}))
            events.append({"event_type": "activity_finished", "activity_instance_id": "a"})
            _ = newest.write_text("\n".join(json.dumps(event) for event in events) + "\n")
            self.assertIn("| writing |", self.render(records={"names": record}))

    def test_checkpointed_ticket_without_an_open_step_waits_for_the_showrunner_to_merge(self) -> None:
        _ = self.ticket(state="checkpointed")
        run = self.root / "closed.jsonl"
        events = [{"event_type": "phase_started"},
                  {"event_type": "pass_started", "pass_instance_id": "p", "pass_kind": "impl"},
                  {"event_type": "phase_finished"}]
        _ = run.write_text("\n".join(json.dumps(event) for event in events) + "\n")
        record: dict[str, object] = {"plan": str(self.root / "plan.md"), "current": None}
        for runs in ([run], []):
            with self.subTest(runs=runs), patch.object(plan_history, "plan_runs", return_value=runs):
                self.assertIn("| waiting for the showrunner to merge |",
                              self.render(records={"names": record}))

    def test_checkpointed_ticket_with_an_open_step_describes_the_activity(self) -> None:
        _ = self.ticket(state="checkpointed")
        self.assertIn("| testing on the Mac |", self.render_open_step("test", "testing on the Mac"))

    def test_eta_has_its_own_column_in_the_production_zone(self) -> None:
        output = self.render_open_step("test", eta="2026-10-28T16:15:00+02:00")
        self.assertIn("| testing | 10:15 | 0 | 0 |", output)
        self.assertNotIn(" · ETA", output)

    def test_eta_column_shows_a_dash_without_a_valid_recorded_eta(self) -> None:
        for eta in ("", "invalid", "2026-10-28T16:15:00"):
            with self.subTest(eta=eta):
                output = self.render_open_step("test", eta=eta)
                self.assertIn("| testing | 0 | 0 |", output)
                self.assertNotIn("ETA", output.splitlines()[0])
                records: dict[str, object] = {
                    "names": {"current": {"eta": {"time": eta}}},
                    "types": {"current": {"eta": {"time": "2026-10-28T16:15:00+02:00"}}},
                }
                mixed = self.render([live_unit("names", "names"), live_unit("types")], records)
                self.assertIn("| names | idle | idle | idle | — | 0 | 0 | 0 |", mixed)
                self.assertIn("| types | exited | idle | idle | 10:15 | 0 | 0 | 0 |", mixed)

    def test_eta_without_an_open_step_keeps_the_idle_step_and_its_own_column(self) -> None:
        record: dict[str, object] = {"plan": str(self.root / "plan.md"),
                                     "current": {"eta": {"time": "2026-10-28T16:15:00+02:00"}}}
        with patch.object(plan_history, "plan_runs", return_value=[]):
            self.assertIn("| idle | idle | 10:15 |", self.render(records={"names": record}))

    def test_built_counts_use_the_decision_family_and_built_at_instead_of_updated_at(self) -> None:
        decision = self.decision("names", "project-style-names")
        self.findings(decision, "built", built_at="2026-10-28T11:00:00+00:00", updated_at="2020-01-01")
        self.findings(decision, "built", built_at="2026-10-27T12:00:00+00:00")
        self.findings(decision, "built", built_at="2026-10-27T11:59:59+00:00")
        self.findings(decision, "built")
        self.findings(self.decision("types", "types"), "built", built_at="2026-10-28T11:00:00+00:00")
        self.assertIn("| 4 | 2 |", self.render())
        self.assertIn("All families: 5 findings built", self.render())

    def test_left_names_approved_and_all_filed_counts_before_the_split_and_age(self) -> None:
        approved = self.decision("approved", "names")
        self.findings(approved, "filed", 1300)
        for state in ("unfiled", "waived", "withdrawn"):
            self.findings(approved, state, 3)
        self.findings(self.decision("declined", "names", "declined"), "filed", 7)
        self.findings(self.decision("unanswered", "names", "unanswered"), "filed", 9)
        self.findings(self.decision("types", "types"), "filed", 11)
        self.findings(self.root / "missing.md", "filed", 13)
        self.refill()
        output = self.render()
        self.assertIn("| 1,300 approved of 1,316 filed: ready 1,234 · changed 20 · structure 30 · other 16 (30 min) |", output)
        self.assertEqual(output.splitlines()[-1],
                         "All families: 0 findings built · 1,311 approved findings left of 1,340 filed · "
                         + "0 built in the last 24 h · no ETA: nothing built in 24 h")

    def test_left_without_a_split_names_approved_and_all_filed_counts(self) -> None:
        self.findings(self.decision("approved", "names"), "filed", 40)
        self.findings(self.decision("unanswered", "names", "unanswered"), "filed", 15)
        self.assertIn("| 40 approved of 55 filed |", self.render())

    def test_left_with_equal_approved_and_filed_counts_shows_only_the_count(self) -> None:
        self.findings(self.decision("approved", "names"), "filed", 1234)
        self.refill(split_at="")
        self.assertIn("| 1,234 |", self.render())

    def test_split_age_uses_whole_minutes_hours_and_days_from_its_offset(self) -> None:
        for measured_at, age in (("2026-10-28T13:59:01+02:00", "0 min"),
                                 ("2026-10-28T11:01:00+00:00", "59 min"),
                                 ("2026-10-28T11:00:00+00:00", "1 h"),
                                 ("2026-10-27T13:00:00+00:00", "23 h"),
                                 ("2026-10-27T12:00:00+00:00", "1 d"),
                                 ("2026-10-25T11:59:00+00:00", "3 d")):
            with self.subTest(measured_at=measured_at):
                split = style_ledger.RecordedSplit(1000, 2000, 3000, 4000, measured_at)
                self.assertEqual(style_units.left_cell(10000, 10000, split, NOW),
                                 f"10,000: ready 1,000 · changed 2,000 · structure 3,000 · other 4,000 ({age})")

    def test_a_first_zero_split_is_recorded_and_still_shows_idle_without_a_refill(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            _ = connection.execute("INSERT INTO refill_results(unit,at,outcome,split_at) VALUES (?,'','',?)",
                                   ("names", "2026-10-28T10:00:00+00:00"))
        self.assertIn("| names | idle | idle | idle | 0 | 0 | "
                      + "0: ready 0 · changed 0 · structure 0 · other 0 (2 h) |", self.render())

    def test_a_built_finding_without_a_decision_uses_its_build_ticket_family(self) -> None:
        ticket = self.ticket(unit="types", family="names", state="merged")
        self.findings(self.root / "missing.md", "built", 5, ticket=ticket, built_at="2026-10-28T11:00:00+00:00")
        self.findings(self.root / "missing.md", "filed", 7, ticket=ticket)
        self.findings(self.root / "missing.md", "built", 3, ticket="missing-ticket")
        self.assertIn("| 5 | 5 | 0 |", self.render())

    def test_combined_unit_sums_pinned_families_once(self) -> None:
        names = self.decision("names", "names")
        types = self.decision("types", "types")
        for decision in (names, types):
            unit_id = frontmatter(decision)["unit"][0]
            _ = decision.write_text(decision.read_text().replace(unit_id, str(self.owners["names"].id)))
        self.findings(names, "built", 2, built_at="2026-10-28T11:00:00+00:00")
        self.findings(types, "built", 3, built_at="2026-10-28T11:00:00+00:00")
        self.findings(names, "filed", 5)
        self.findings(types, "filed", 7)
        _ = staff.rename(self.owners["names"].id, "cargo-liner-style")
        write_style_units(self.doc, (style_config.StyleUnitAssignment(
            "cargo-liner-style", ("names", "values", "types", "modules")),))
        output = self.render([live_unit("cargo-liner-style")])
        self.assertIn("| cargo-liner-style | exited | idle | idle | 5 | 5 | 12 |", output)
        self.assertIn("All families: 5 findings built · 12 approved findings left · 5 built", output)

    def test_total_with_a_rate_counts_all_families_once_and_uses_thousands_commas(self) -> None:
        names = self.decision("names", "names")
        types = self.decision("types", "types")
        self.findings(names, "built", 1200, built_at="2026-10-28T11:00:00+00:00")
        self.findings(names, "built", 34, built_at="2026-10-20T11:00:00+00:00")
        self.findings(types, "built", 100, built_at="2026-10-28T11:00:00+00:00")
        self.findings(names, "filed", 2600)
        self.findings(types, "filed", 1300)
        units = [live_unit("names", "names"), live_unit("types", "types")]
        output = self.render(units)
        self.assertEqual(output.splitlines()[-1], "All families: 1,334 findings built · 3,900 approved findings left · 1,300 built in the last 24 h · "
                         + "ETA at that rate 2026-10-31")
        self.assertIn("| 1,234 | 1,200 | 2,600 |", output)

    def test_total_names_all_filed_findings_and_uses_only_approved_findings_for_eta(self) -> None:
        names = self.decision("names", "names")
        self.findings(names, "built", 10, built_at="2026-10-28T11:00:00+00:00")
        self.findings(names, "filed", 20)
        self.findings(self.decision("unanswered", "names", "unanswered"), "filed", 30)
        self.assertEqual(self.render().splitlines()[-1],
                         "All families: 10 findings built · 20 approved findings left of 50 filed · "
                         + "10 built in the last 24 h · ETA at that rate 2026-10-30")

    def test_total_counts_unanswered_findings_without_a_unit_once_for_a_shared_ledger(self) -> None:
        self.findings(self.decision("approved", "names"), "filed")
        unanswered = self.root / "unanswered.md"
        _ = unanswered.write_text("---\nstatus: open\n---\n", encoding="utf-8")
        self.findings(unanswered, "filed")
        output = self.render([live_unit("names", "names"), live_unit("types", "types")])
        self.assertIn("| names | idle | idle | idle | 0 | 0 | 1 |", output)
        self.assertIn("| types | idle | idle | idle | 0 | 0 | 0 |", output)
        self.assertEqual(output.splitlines()[-1],
                         "All families: 0 findings built · 1 approved findings left of 2 filed · "
                         + "0 built in the last 24 h · no ETA: nothing built in 24 h")

    def test_total_counts_filed_findings_with_missing_or_unreadable_decisions(self) -> None:
        self.findings(self.root / "missing.md", "filed")
        unreadable = self.root / "unreadable.md"
        _ = unreadable.write_bytes(b"\xff")
        self.findings(unreadable, "filed")
        output = self.render()
        self.assertIn("| names | idle | idle | idle | 0 | 0 | 0 |", output)
        self.assertEqual(output.splitlines()[-1],
                         "All families: 0 findings built · 0 approved findings left of 2 filed · "
                         + "0 built in the last 24 h · no ETA: nothing built in 24 h")

    def test_schema_24_uses_merged_ticket_or_finding_time_without_writing(self) -> None:
        decision = self.decision("names", "names")
        merged = self.ticket(number="1", state="merged")
        old_merge = self.ticket(number="2", state="merged")
        pending = self.ticket(number="3", state="checkpointed")
        old = "2026-10-20T11:00:00+00:00"
        self.findings(decision, "built", 2, ticket=merged, updated_at=old)
        self.findings(decision, "built", 3, ticket=old_merge)
        self.findings(decision, "built", 4, ticket=pending)
        self.findings(decision, "built", ticket="missing")
        self.findings(decision, "built")
        self.findings(decision, "filed", 16)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET updated_at=? WHERE id IN (?,?)", (old, old_merge, pending))
            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN built_at")
            _ = connection.execute("DROP TABLE refill_results")
            _ = connection.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (24)")
        before = self.database.read_bytes()
        with patch.object(style_ledger, "Ledger", side_effect=AssertionError("no migration")):
            output = self.render()
        self.assertEqual(output.splitlines()[-1],
                         "All families: 11 findings built · 16 approved findings left · 8 built in the last 24 h · ETA at that rate 2026-10-30")
        self.assertIn("| 11 | 8 | 16 |", output)
        self.assertEqual(self.database.read_bytes(), before)

    def test_legacy_ledgers_without_ticket_metadata_use_finding_time_read_only(self) -> None:
        decision = self.decision("names", "names")
        self.findings(decision, "built", 2)
        self.findings(decision, "built", updated_at="2026-10-20T11:00:00+00:00")
        self.findings(decision, "filed", 4)
        for missing in ("tickets", "build_ticket", "both"):
            with self.subTest(missing=missing):
                database = self.root / f"without-{missing}.sqlite"
                with (closing(sqlite3.connect(self.database)) as source,
                      closing(sqlite3.connect(database)) as connection):
                    source.backup(connection)
                    with connection:
                        _ = connection.execute("ALTER TABLE held_findings DROP COLUMN built_at")
                        if missing in ("tickets", "both"):
                            _ = connection.execute("DROP TABLE tickets")
                        if missing in ("build_ticket", "both"):
                            _ = connection.execute("ALTER TABLE held_findings DROP COLUMN build_ticket")
                before = database.read_bytes()
                output = style_units.table([live_unit("names")], {}, doc=self.doc, now=NOW, zone=ZONE,
                                           ledger_paths={"names": database})
                self.assertIn("| 3 | 2 | 4 |", output)
                self.assertEqual(output.splitlines()[-1],
                                 "All families: 3 findings built · 4 approved findings left · 2 built in the last 24 h · ETA at that rate 2026-10-30")
                self.assertEqual(database.read_bytes(), before)

    def test_schema_25_uses_built_at_even_when_updated_at_disagrees(self) -> None:
        decision = self.decision("names", "names")
        self.findings(decision, "built", 2, built_at="2026-10-28T11:00:00+00:00",
                      updated_at="2026-10-20T11:00:00+00:00")
        self.findings(decision, "built", 3, built_at="2026-10-20T11:00:00+00:00")
        self.findings(decision, "filed", 4)
        before = self.database.read_bytes()
        self.assertEqual(self.render().splitlines()[-1],
                         "All families: 5 findings built · 4 approved findings left · 2 built in the last 24 h · ETA at that rate 2026-10-30")
        self.assertEqual(self.database.read_bytes(), before)

    def test_total_without_a_recent_build_has_no_eta(self) -> None:
        decision = self.decision("names", "names")
        self.findings(decision, "built", 1234, built_at="2026-10-01T12:00:00+00:00")
        self.findings(decision, "filed", 2345)
        self.assertEqual(self.render().splitlines()[-1],
                         "All families: 1,234 findings built · 2,345 approved findings left · 0 built in the last 24 h · no ETA: nothing built in 24 h")

    def test_each_decision_is_read_once_across_groups_and_shared_database_units(self) -> None:
        decision = self.decision("names", "names")
        self.findings(decision, "filed")
        self.findings(decision, "built", built_at="2026-10-28T10:00:00+00:00")
        self.findings(decision, "built", built_at="2026-10-28T11:00:00+00:00")
        with patch.object(style_units, "decision_answer", wraps=proposal_issue.decision_answer) as answer:
            _ = self.render([live_unit("names"), live_unit("types")])
        self.assertEqual(answer.call_count, 1)

    def test_missing_database_or_tables_give_empty_data_without_creating_them(self) -> None:
        for missing in ("tickets", "held_findings", "refill_results"):
            with self.subTest(table=missing):
                database = self.root / (missing + ".sqlite")
                with (closing(sqlite3.connect(self.database)) as source,
                      closing(sqlite3.connect(database)) as connection):
                    source.backup(connection)
                    with connection:
                        _ = connection.execute(f"DROP TABLE {missing}")
                before = database.read_bytes()
                output = style_units.table([live_unit("names")], {}, doc=self.doc, now=NOW, zone=ZONE,
                                           ledger_paths={"names": database})
                self.assertIn("| names | exited | idle | idle | 0 | 0 | 0 |", output)
                self.assertEqual(database.read_bytes(), before)
        database = self.root / "absent" / "ledger.sqlite"
        output = style_units.table([live_unit("names")], {}, doc=self.doc, now=NOW, zone=ZONE,
                                   ledger_paths={"names": database})
        self.assertIn("All families: 0 findings built · 0 approved findings left", output)
        self.assertFalse(database.parent.exists())

    def test_the_ledger_is_opened_once_read_only_and_a_write_through_that_connection_fails(self) -> None:
        connect = sqlite3.connect
        opened: list[str] = []

        def read_only_connection(database: str, *, uri: bool) -> sqlite3.Connection:
            self.assertTrue(uri)
            self.assertEqual(database, self.database.resolve().as_uri() + "?mode=ro")
            connection = connect(database, uri=uri)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                _ = connection.execute("CREATE TABLE forbidden(value TEXT)")
            opened.append(database)
            return connection

        before = self.database.read_bytes()
        with (patch.object(sqlite3, "connect", side_effect=read_only_connection),
              patch.object(style_ledger, "Ledger", side_effect=AssertionError("no migrations")),
              patch.object(style_ledger, "open_ledger", side_effect=AssertionError("no writer"))):
            _ = self.render([live_unit("names"), live_unit("types")])
        self.assertEqual(len(opened), 1)
        self.assertEqual(self.database.read_bytes(), before)

    def test_an_explicit_ledger_path_keeps_ticket_and_counts_when_the_phase_record_is_unavailable(self) -> None:
        _ = self.ticket(count=3)
        self.findings(self.decision("approved", "names"), "filed", 7)
        records: dict[str, object] = {"names": {"unavailable": "plan cannot be read"}}
        with patch.object(style_ledger, "ledger_location", side_effect=AssertionError("the caller resolved the path")):
            output = self.render(records=records)
        self.assertIn("| names | idle | #42 · comments-name-code-constructs · cargo-liner · 3 findings | starting 3 findings | 0 | 0 | 7 |", output)

    def test_unit_names_come_from_staff_and_ticket_cells_escape_pipes(self) -> None:
        _ = self.ticket(rule="global:rust/a|b.md")
        units = [live_unit("names", "another-session"), live_unit("types")]
        output = self.render(units)
        self.assertIn("| names | idle | #42 · a\\|b · cargo-liner ·", output)
        self.assertIn("| types | exited | idle |", output)
        self.assertNotIn("another-session", output)


if __name__ == "__main__":
    _ = unittest.main()
