"""The coverage report presents the ledger's committed coverage and report deltas."""

from __future__ import annotations

from scripts.style.fixture_storage_test_support import fast_fixture_storage
from scripts.style.ledger_test_support import ticket_owner_id

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, TypedDict, cast, final, override
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.style import coverage_report, style_config
from scripts.production.cli_fixture import invoke_cli, process_boundary, process_boundary_for_case
from scripts.style.ledger_test_support import write_style_units
from scripts.style import rules
from scripts.style import style_ledger
from scripts.style import style_rules
from scripts.production.staff_test_support import fixture_member, isolated_staff_file, recorded_showrunner, unit_membership

from scripts.style.style_reader_test_support import python_reader


def setUpModule() -> None:
    _ = unittest.enterModuleContext(python_reader())


@dataclass(frozen=True)
class ReportRuleRow:
    name: str
    tier: str
    current: str
    stale: str
    open: str
    awaiting_merge: str
    held: str
    done: str


class SavedRuleProgress(TypedDict):
    done: bool
    cells_total: int


class SavedReport(TypedDict):
    rules: dict[str, SavedRuleProgress]
    proposals: list[str]
    files_by_day: dict[str, int]


@final
class CoverageReportTests(unittest.TestCase):
    def test_undelivered_report_does_not_advance_baseline(self) -> None:
        rule = self.rule("read")
        self.sync()
        _ = self.report()
        with style_ledger.open_ledger(self.repo) as ledger:
            snapshot = ledger.database.parent / "last_report.json"
        before = snapshot.read_bytes()
        for path in self.sources:
            self.record(rule, path)
        with mock.patch("builtins.print", side_effect=InterruptedError("stop before delivery")):
            with self.assertRaises(InterruptedError):
                _ = coverage_report.main(["--repo", str(self.repo)])
        self.assertEqual(snapshot.read_bytes(), before)
        self.assertIn("1 rule gained", self.report().stdout)

    root: Path = Path()
    repo: Path = Path()
    rule_dir: Path = Path()
    tip: str = ""
    repository_seed: ClassVar[Path]
    repository_tip: ClassVar[str]
    sources: tuple[str, ...] = tuple(
        f"crates/{crate}/src/{name}.rs"
        for crate in ("alpha", "beta") for name in ("lib", "other")
    )

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        _ = cls.enterClassContext(fast_fixture_storage())
        cls.repository_seed = Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "sample"
        builder = cls(methodName="runTest")
        builder.repo = cls.repository_seed
        builder.build_repository()
        cls.repository_tip = builder.tip

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "sample"
        self.rule_dir = self.root / "nate_style/rust"
        _ = shutil.copytree(self.repository_seed, self.repo, symlinks=True)
        self.tip = self.repository_tip
        _ = self.git("update-index", "--refresh")
        self.rule_dir.mkdir(parents=True)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "STYLE_LEDGER_STATE_DIR": str(self.root / "state"),
            "STYLE_HISTORY_NATE_STYLE_DIR": str(self.rule_dir.parent),
            "USER_ZONE": "America/New_York",
        })))
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.rule_dir.parent))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = fixture_member("showrunner", name="report")

    def build_repository(self) -> None:
        self.repo.mkdir()
        _ = self.git("init", "-q", "--initial-branch=main")
        _ = self.git("config", "user.name", "Coverage report tests")
        _ = self.git("config", "user.email", "coverage@example.invalid")
        _ = self.git("config", "commit.gpgsign", "false")
        _ = self.git("config", "core.fsync", "none")
        self.write("Cargo.toml", '[workspace]\nmembers = ["crates/alpha", "crates/beta"]\n')
        for crate in ("alpha", "beta"):
            self.write(f"crates/{crate}/Cargo.toml", f'[package]\nname = "{crate}"\nversion = "0.1.0"\n')
        for source in self.sources:
            self.write(source, "pub fn value() -> u32 { 1 }\n")
        self.tip = self.commit("Create report workspace")

    def git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *arguments],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def write(self, relative: str, content: str) -> None:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(content)

    def commit(self, message: str) -> str:
        _ = self.git("add", "--all")
        _ = self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def rule(self, name: str, metadata: str = "tier: C\nfamily: names\ninput_scope: file\n") -> str:
        _ = (self.rule_dir / f"{name}.md").write_text(f"---\n{metadata}---\n# {name}\n")
        return f"global:rust/{name}.md"

    def sync(self, *, style_branch: str = "style/main") -> None:
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.set_tip(self.tip, style_branch)

    def record(self, rule: str, path: str, verdict: style_ledger.Verdict = "clean") -> None:
        definition = next(row for row in rules.load_rules(self.repo)
                          if row.rule_id == rule.removesuffix("#uncovered"))
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.record(rule, path, self.tip, definition.blob, verdict, ticket="40001", worker="test",
                          input_scope=style_ledger.DeclaredInputScope.RULE)

    def report(self, *arguments: str, success: bool = True) -> subprocess.CompletedProcess[str]:
        command = ["--repo", str(self.repo), *arguments]
        if process_boundary_for_case(self):
            result = subprocess.run(
                [str(Path(__file__).resolve().parents[1] / "lib/py"),
                 str(Path(__file__).with_name("coverage_report.py")), *command],
                check=False, capture_output=True, text=True,
            )
        else:
            result = invoke_cli(coverage_report, lambda: coverage_report.main(sys.argv[1:]),
                                command, dict(os.environ), Path.cwd())
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def rows(self, output: str) -> dict[str, ReportRuleRow]:
        rows: dict[str, ReportRuleRow] = {}
        for line in output.splitlines():
            if not line.startswith("|"):
                continue
            fields = [field.strip() for field in line.strip().strip("|").split("|")]
            if fields[0] == "Rule" or set(fields[0]) <= {"-", ":", " "}:
                continue
            self.assertEqual(len(fields), 8, line)
            row = ReportRuleRow(*fields)
            self.assertNotIn(row.name, rows, output)
            rows[row.name] = row
        return rows

    def held(self, rule: str, *, line: int = 1) -> str:
        definition = next(row for row in rules.load_rules(self.repo) if row.rule_id == rule)
        with style_ledger.open_ledger(self.repo) as ledger:
            return ledger.hold(rule, self.sources[0], line, "pub fn value() {}", "rename",
                               "value", "count", definition.blob, "40001").finding_id

    def staff_units(self, *units: str) -> None:
        doc = self.repo / ".fixture-tool-based-ui-production.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        _ = doc.write_text(f"# Style production\n- **Kind:** style\n- **Branch point:** main\n"
                           + "- **Merge branch:** style/main\n")
        assignments = tuple(style_config.StyleUnitAssignment(
            next((unit for unit in units if unit == family or unit.endswith("-" + family)), f"sample-style-{family}"),
            (family,)) for family in cast(tuple[rules.Family, ...], ("names", "types", "values", "modules")))
        write_style_units(doc, assignments)
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = recorded_showrunner("sample-style", doc)
        for unit in units:
            _ = unit_membership("sample-style", unit)


    def test_report_skips_both_style_branch_names_without_a_registration(self) -> None:
        _ = self.git("branch", "style/main")
        _ = self.git("branch", "sample-style-worktree")
        self.sync(style_branch="sample-style-worktree")

        self.assertIn(f"synced main {self.tip[:7]}", self.report().stdout)

        _ = self.git("branch", "-m", "main", "z-parent")
        self.assertIn(f"synced z-parent {self.tip[:7]}", self.report().stdout)

    def test_report_reads_configured_units_without_a_family_suffix(self) -> None:
        self.sync()
        with style_ledger.open_ledger(self.repo) as ledger:
            self.assertEqual(coverage_report.production(ledger, self.tip).units, ())
            self.staff_units("cargo-liner-style")
            doc = self.repo / ".fixture-tool-based-ui-production.md"
            write_style_units(doc, (style_config.StyleUnitAssignment(
                "cargo-liner-style", ("names", "types", "values", "modules")),))
            for kind in ("style", "product"):
                with self.subTest(kind=kind):
                    text = doc.read_text().replace("**Kind:** style", f"**Kind:** {kind}")
                    if kind == "product":
                        text = text.replace("**Merge branch:** style/main", "**Merge branch:** main")
                        text = text.replace("## Style units", "### Style units ###")
                    _ = doc.write_text(text)
                    production = coverage_report.production(ledger, self.tip)
                    self.assertEqual(production.units, ("cargo-liner-style",))
                    self.assertEqual(production.name, "sample-style")
                    self.assertEqual(production.branch_point, "main")

    def test_report_finds_a_moved_ticket_by_the_declared_full_unit_id(self) -> None:
        rule = self.rule("read")
        self.sync()
        self.staff_units("names")
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha",
                              list(self.sources[:2]), [rule])
            ledger.ticket_assign("1", "main")
            from scripts.production import staff
            owner = staff.initial_snapshot().find(kind="unit")[0]
            _ = staff.rename(owner.id, "sample-style-names")
        output = self.report("--rule", "read").stdout
        self.assertIn("1", output)
        self.assertNotIn("Open tickets: none", output)

    def test_report_shows_each_widened_path_of_an_open_ticket_under_its_line(self) -> None:
        rule = self.rule("read")
        self.sync()
        self.staff_units("names")
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.ticket_add("1", ticket_owner_id("names"), "read", "names", "crates/alpha",
                              list(self.sources[:2]), [rule])
            ledger.ticket_assign("1", "main")
            database = ledger.database
        # Only a proposal ticket widens; the report shows the rows of any open ticket.
        with closing(sqlite3.connect(database)) as connection, connection:
            _ = connection.execute("INSERT INTO ticket_widened_paths VALUES (?,?,?,?,?)",
                                   ("1", "crates/alpha/src/extra.rs", "the move needs a new file",
                                    "showrunner", "2026-10-25T23:06:34+00:00"))
        lines = self.report("--rule", "read").stdout.splitlines()
        opened = next(index for index, line in enumerate(lines) if line.startswith("1 · assigned"))
        self.assertEqual(lines[opened + 1], "widened: crates/alpha/src/extra.rs — the move needs a new file "
                         + "(showrunner, 2026-10-25T23:06:34+00:00)")

    def test_manifest_structure_progress_counts_crates_while_file_structure_counts_files(self) -> None:
        manifest = self.rule("manifests", "tier: D\nfamily: modules\ninput_scope: manifest\n")
        structure = self.rule("structure", "tier: D\nfamily: modules\n")
        self.sync()
        self.record(manifest, "crates/alpha")
        self.record(structure, self.sources[0])
        rows = self.rows(self.report().stdout)
        self.assertEqual(rows["manifests"].current, "1 of 2 crates")
        self.assertEqual(rows["structure"].current, "1 of 4 files")

    @process_boundary
    def test_rows_cover_each_counted_tier_and_held_and_waived_judgments_still_finish_a_rule(self) -> None:
        _ = self.rule("lint", "tier: A\nmechanism: clippy\n")
        listed = self.rule("listed", "tier: B\nfamily: names\ninput_scope: file\npre_filter: value\n")
        read = self.rule("read")
        structure = self.rule("structure", "tier: D\nfamily: modules\n")
        _ = self.rule("process", "tier: E\n")
        self.sync()
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.lint_record(self.tip, "clippy", True, {})
        _ = self.held(read)
        for path in self.sources:
            self.record(listed, path)
            self.record(read, path, "held" if path == self.sources[0] else "waived")
        for path in self.sources:
            self.record(structure, path)

        output = self.report().stdout
        rows = self.rows(output)

        self.assertEqual({name: row.tier for name, row in rows.items()}, {
            "lint": "A", "listed": "B", "read": "C", "structure": "D",
        })
        self.assertEqual(rows["read"].current, "4 (100%)")
        self.assertEqual(rows["read"].held, "1")
        self.assertEqual(rows["read"].done, "yes, 1 held")
        self.assertEqual(rows["structure"].current, "4 of 4 files")
        self.assertEqual(rows["listed"].done, "yes")
        self.assertIn("Rules done: 4 of 4 (1 by lint)", output)

    def test_partial_rule_combines_both_components_without_a_pseudo_rule_row(self) -> None:
        partial = self.rule("partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                            + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n")
        self.sync()
        for path in self.sources:
            self.record(partial, path)
        first = self.report().stdout
        self.assertEqual(set(self.rows(first)), {"partial"})
        self.assertEqual(self.rows(first)["partial"].current, "4 (50%)")
        self.assertEqual(self.rows(first)["partial"].open, "4")
        self.assertTrue(self.rows(first)["partial"].done.startswith("no"), first)
        self.assertNotIn("#uncovered", first)
        for path in self.sources:
            self.record(partial + "#uncovered", path)
        completed = self.report().stdout
        self.assertEqual(self.rows(completed)["partial"].current, "8 (100%)")
        self.assertEqual(self.rows(completed)["partial"].done, "yes")
        _ = (self.rule_dir / "partial.md").write_text((self.rule_dir / "partial.md").read_text() + "New requirement\n")
        stale = self.report().stdout
        self.assertEqual(self.rows(stale)["partial"].stale, "8")
        self.assertEqual(self.rows(stale)["partial"].current, "0 (0%)")
        self.assertNotIn("#uncovered", stale)

    def test_zero_listed_sites_still_require_the_uncovered_read(self) -> None:
        partial = self.rule("zero-sites", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                            + "  kind: regex\n  pattern: absent_marker\n  surface: partial\n  uncovered: other names\n")
        self.sync()
        initial = self.rows(self.report().stdout)["zero-sites"]
        self.assertEqual((initial.current, initial.open), ("0 (0%)", "4"))
        self.assertTrue(initial.done.startswith("no"))
        for path in self.sources:
            self.record(partial + "#uncovered", path)
        completed = self.report().stdout
        self.assertEqual(self.rows(completed)["zero-sites"].done, "yes")
        self.assertIn("Rules done: 1 of 1", completed)

    def test_header_numbers_and_local_times_match_the_ledger_summary(self) -> None:
        read = self.rule("read")
        self.sync()
        _ = self.report()
        for path in self.sources:
            self.record(read, path)
        finding = self.held(read)
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.file_held(finding, self.root / "proposal.md")
        self.write(self.sources[0], "pub fn changed() {}\n")
        self.tip = self.commit("Make one cell stale")
        self.sync()
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.handoff_add(self.tip)
            summary = ledger.summary()
        output = self.report().stdout
        self.assertIn(f"Rules done: {summary.rules_done} of {summary.rules_total}", output)
        percentage = f"{summary.cells_current_pct:.1f}".removesuffix(".0")
        self.assertIn(f"cells current {percentage}%", output)
        self.assertIn(f"stale {summary.stale}", output)
        self.assertTrue(output.startswith("sample-style — synced main "), output)
        self.assertIn(", 4 files", output.splitlines()[0])
        self.assertIn(summary.synced_tip[:7], output.splitlines()[0])
        self.assertIn(summary.synced_at.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M %Z"), output.splitlines()[0])
        self.assertIsInstance(summary.waiting, style_ledger.PendingHandoffs)
        if isinstance(summary.waiting, style_ledger.PendingHandoffs):
            oldest = summary.waiting.oldest_pending_since.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M")
            self.assertEqual(
                next(line for line in output.splitlines() if line.startswith("Waiting to merge back:")),
                f"Waiting to merge back: 1 checkpoint, oldest {oldest}",
            )
        self.assertIn(f"{summary.proposals} proposal filed", output)

    def test_header_rounds_two_of_three_current_cells_to_one_decimal(self) -> None:
        read = self.rule("read")
        (self.repo / self.sources[-1]).unlink()
        self.tip = self.commit("Keep three coverage cells")
        self.sync()
        for path in self.sources[:2]:
            self.record(read, path)

        output = self.report().stdout

        self.assertIn("cells current 66.7%", output.splitlines()[1])
        self.assertEqual(self.rows(output)["read"].current, "2 (66.7%)")

    def test_replacing_a_filed_proposal_counts_the_new_identity(self) -> None:
        read = self.rule("read")
        self.sync()
        first = self.held(read)
        duplicate = self.held(read, line=2)
        old_proposal = self.root / "old.md"
        new_proposal = self.root / "new.md"
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.file_held(first, old_proposal)
            ledger.file_held(duplicate, old_proposal)
            snapshot = ledger.database.parent / "last_report.json"
        initial = self.report().stdout
        self.assertIn("1 proposal filed.", initial.splitlines()[-1])
        stored = cast(SavedReport, json.loads(snapshot.read_text()))
        self.assertEqual(stored["proposals"], [str(old_proposal)])

        replacement = self.held(read, line=3)
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.waive_held(first, style_ledger.WaiveByPerson("nate"))
            ledger.waive_held(duplicate, style_ledger.WaiveByPerson("nate"))
            ledger.file_held(replacement, new_proposal)
        output = self.report().stdout

        self.assertEqual(output.splitlines()[-1],
                         'Since last report: 0 rules gained, 0 lost "done"; 1 proposal filed.')
        stored = cast(SavedReport, json.loads(snapshot.read_text()))
        self.assertEqual(stored["proposals"], [str(new_proposal)])

    def test_snapshot_with_integer_proposal_count_is_refused(self) -> None:
        _ = self.rule("read")
        self.sync()
        _ = self.report()
        with style_ledger.open_ledger(self.repo) as ledger:
            snapshot = ledger.database.parent / "last_report.json"
        stored = cast(SavedReport, json.loads(snapshot.read_text()))
        invalid = json.dumps({**stored, "proposals": 1}) + "\n"
        _ = snapshot.write_text(invalid)

        result = self.report(success=False)

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("invalid report snapshot", result.stderr)
        self.assertEqual(snapshot.read_text(), invalid)

    def test_all_legacy_catalog_has_an_empty_table_and_no_done_rules(self) -> None:
        _ = self.rule("legacy", "mechanism: llm\n")
        _ = self.rule("old-tool", "mechanism: clippy\n")
        self.sync()
        output = self.report().stdout
        self.assertIn("Rules done: 0 of 0", output)
        self.assertIn("Unclassified: 2 rules — pull nate_style", output)
        self.assertEqual(self.rows(output), {})
        self.assertIn("| Awaiting merge |", output)
        self.assertIn("Waiting to merge back: none", output)

    def test_mixed_catalog_counts_only_classified_coverage_rules(self) -> None:
        _ = self.rule("legacy", "mechanism: llm\n")
        _ = self.rule("read")
        _ = self.rule("process", "tier: E\n")
        self.sync()
        output = self.report().stdout
        self.assertEqual(set(self.rows(output)), {"read"})
        self.assertIn("Rules done: 0 of 1", output)
        self.assertIn("Unclassified: 1 rules — pull nate_style", output)
        lines = output.splitlines()
        header_index = next(index for index, line in enumerate(lines) if line.startswith("Rules done:"))
        self.assertEqual(lines[header_index + 1], "Unclassified: 1 rules — pull nate_style")

    def test_duplicate_stems_use_full_ids_and_ambiguous_filter_lists_them(self) -> None:
        global_rule = self.rule("shared")
        self.write("docs/alpha/style/shared.md", "---\ntier: C\nfamily: names\ninput_scope: file\n---\n# Shared\n")
        local_rule = "local:docs/alpha/style/shared.md"
        self.tip = self.commit("Add member rule")
        self.sync()
        self.assertEqual(set(self.rows(self.report().stdout)), {global_rule, local_rule})
        refused = self.report("--rule", "shared", success=False)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        for rule in (global_rule, local_rule):
            self.assertIn(rule, refused.stderr)
        selected = self.report("--rule", local_rule).stdout
        self.assertEqual(set(self.rows(selected)), {local_rule})

    def test_rule_filter_includes_only_matching_assigned_or_checkpointed_tickets(self) -> None:
        selected = self.rule("selected")
        other = self.rule("other")
        self.sync()
        units = ("names", "sample-style-names", "other-style-names", "types")
        self.staff_units(*units)
        with style_ledger.open_ledger(self.repo) as ledger:
            for number, rule in enumerate((selected, selected, selected, other), start=1):
                unit = units[number - 1]
                ticket = str(number)
                path = self.sources[number - 1]
                ledger.ticket_add(ticket, ticket_owner_id(unit), "read", "names", path.split("/src/")[0], [path], [rule])
                if number != 3:
                    ledger.ticket_assign(ticket, "main")
                if number == 2:
                    definition = next(row for row in rules.load_rules(self.repo) if row.rule_id == rule)
                    ledger.record(rule, path, self.tip, definition.blob, "clean", ticket=ticket, worker="test")
                    ledger.ticket_checkpoint(ticket, self.tip)
        output = self.report("--rule", "selected").stdout
        self.assertEqual(set(self.rows(output)), {"selected"})
        tickets = output.partition("Open tickets:\n")[2].partition("\n\n")[0]
        self.assertCountEqual(
            [line.split(" · ")[:2] for line in tickets.splitlines()],
            [["1", "assigned"], ["2", "checkpointed"]],
        )

    def test_crate_filter_limits_cells_and_prints_the_oldest_open_ticket(self) -> None:
        read = self.rule("read")
        self.sync()
        self.staff_units("names", "sample-style-names", "types")
        for path in self.sources[:2]:
            self.record(read, path)
        with style_ledger.open_ledger(self.repo) as ledger:
            # The oldest ticket belongs to the other crate.
            for identity, unit, crate, day in (
                ("1", "names", "alpha", "2026-10-01"),
                ("2", "sample-style-names", "alpha", "2026-10-02"),
                ("2001", "types", "beta", "2026-09-30"),
            ):
                with mock.patch.object(style_ledger, "_now", return_value=f"{day}T12:00:00+00:00"):
                    path = self.sources[1] if identity == "2" else f"crates/{crate}/src/lib.rs"
                    ledger.ticket_add(identity, ticket_owner_id(unit), "read", "names", "crates/" + crate, [path], [read])
                ledger.ticket_assign(identity, "main")
        output = self.report("--crate", "crates/alpha").stdout
        row = self.rows(output)["read"]
        self.assertEqual((row.current, row.open, row.done), ("2 (100%)", "0", "yes"))
        oldest = output.partition("Oldest open ticket: ")[2].partition("\n\n")[0]
        self.assertEqual(oldest.split(" · ")[:2], ["1", "assigned"])
        self.assertEqual(len(oldest.splitlines()), 1)

    def test_report_counts_coverage_once_and_adds_one_pass_only_for_a_crate(self) -> None:
        read = self.rule("read")
        _ = self.rule("partial", "tier: B\nfamily: names\ninput_scope: file\ncandidates:\n"
                      + "  kind: regex\n  pattern: value\n  surface: partial\n  uncovered: other names\n")
        self.sync()
        for path in self.sources[:2]:
            self.record(read, path)
        with style_ledger.open_ledger(self.repo) as ledger:
            for crate, passes in (("", 1), ("crates/alpha", 2)):
                with self.subTest(crate=crate):
                    with (
                        mock.patch.object(ledger, "_coverage", wraps=cast(object, getattr(ledger, "_coverage"))) as coverage,
                        mock.patch.object(ledger, "status", side_effect=AssertionError("report parsed status text")),
                    ):
                        output = coverage_report.render_report(ledger, crate=crate)
                        self.assertEqual(coverage.call_count, passes)
                    row = self.rows(output)["read"]
                    self.assertEqual(row.current, "2 (100%)" if crate else "2 (50%)")
                    self.assertEqual(row.done, "yes" if crate else "no")
                    self.assertIn("Rules done: 0 of 2", output)

    def test_awaiting_merge_is_neither_current_nor_done_until_sync_after_merge(self) -> None:
        read = self.rule("read")
        self.sync()
        for path in self.sources[1:]:
            self.record(read, path)
        _ = self.git("checkout", "-qb", "style/main")
        self.write(self.sources[0], "pub fn corrected() {}\n")
        self.tip = self.commit("Judge corrected source on style branch")
        self.record(read, self.sources[0], "fixed")
        before = self.report().stdout
        row = self.rows(before)["read"]
        self.assertEqual((row.current, row.awaiting_merge, row.open), ("3 (75%)", "1", "0"))
        self.assertTrue(row.done.startswith("no"))
        self.assertIn("cells current 75%", before)
        self.assertIn("awaiting merge 1", before)
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--ff-only", "style/main")
        self.sync()
        after = self.report().stdout
        row = self.rows(after)["read"]
        self.assertEqual((row.current, row.awaiting_merge, row.done), ("4 (100%)", "0", "yes"))
        self.assertIn("Rules done: 1 of 1", after)
        self.assertIn("awaiting merge 0", after)

    def test_snapshot_is_beside_the_temp_ledger_and_drives_gained_lost_and_proposal_deltas(self) -> None:
        gained = self.rule("gained")
        lost = self.rule("lost")
        self.sync()
        for path in self.sources:
            self.record(lost, path)
        _ = self.report()
        with style_ledger.open_ledger(self.repo) as ledger:
            snapshot = ledger.database.parent / "last_report.json"
        self.assertTrue(snapshot.is_relative_to(self.root / "state"), snapshot)
        self.assertTrue(snapshot.is_file(), snapshot)
        previous = snapshot.read_text()
        stored = cast(SavedReport, json.loads(previous))
        self.assertEqual(stored["rules"], {
            lost: {"done": True, "cells_total": 4},
            gained: {"done": False, "cells_total": 4},
        })
        self.assertEqual(stored["proposals"], [])
        self.write("crates/alpha/src/new.rs", "pub fn extra() {}\n")
        self.tip = self.commit("Add an unreviewed file")
        self.sync()
        for path in (*self.sources, "crates/alpha/src/new.rs"):
            self.record(gained, path)
        finding = self.held(gained)
        with style_ledger.open_ledger(self.repo) as ledger:
            ledger.file_held(finding, self.root / "proposal.md")
        changed = self.report().stdout
        self.assertEqual(changed.splitlines()[-1],
                         'Since last report: 1 rule gained, 1 lost "done" to new files; 1 proposal filed.')
        self.assertNotEqual(snapshot.read_text(), previous)
        repeated = self.report().stdout
        self.assertEqual(repeated.splitlines()[-1],
                         'Since last report: 0 rules gained, 0 lost "done"; 0 proposals filed.')


if __name__ == "__main__":
    _ = unittest.main()
