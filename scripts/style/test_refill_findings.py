"""Compare stored finding footprints with a full computation."""

from __future__ import annotations

import sqlite3
import unittest
from collections.abc import Callable
from contextlib import AbstractContextManager, closing
from dataclasses import replace
from pathlib import Path
from typing import cast, final
from unittest import mock

from scripts.style import style_reader
from scripts.style import style_ledger, style_plan
from scripts.style.ledger_test_support import LedgerTestCase, PARENT_FILE, ticket_owner_id
from scripts.style.refill_findings import encode_proof


@final
class FindingResultsTests(LedgerTestCase):
    def test_a_row_change_reads_only_its_own_subscribers(self) -> None:
        ledger, rule, finding = self.site_fixture(source="fn work() {}\n", line=1, before="work")
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            # The trigger reads the subscribers of the changed row, not every subscriber of the table.
            _ = connection.executemany("INSERT INTO refill_dependencies VALUES (?,?,?,?,'')",
                                       [(table, f"unrelated-{index}", "git_object", f"object-{index}")
                                        for table in ("refill_findings", "refill_cells") for index in range(20000)])
            steps: list[int] = []
            connection.set_progress_handler(lambda: steps.append(1) and 0, 1000)
            _ = connection.execute("UPDATE held_findings SET path=?,line=1 WHERE finding_id=?", (self.sources[1], finding.finding_id))
            _ = connection.execute("UPDATE judgments SET verdict=verdict WHERE rule=?", (rule,))
            # The coverage read walks the dependencies of its own catalog's cells, not every stored git object.
            _ = connection.execute(style_ledger.SYNCED_CELL_OBJECTS, ("another-catalog",)).fetchall()
            connection.set_progress_handler(None, 0)
            self.assertLess(len(steps), 20)

    def test_a_built_self_rename_reads_its_owner_at_the_ticket_checkpoint(self) -> None:
        ledger = self.ledger()
        method = ("pub struct Parent;\n\nimpl Parent {\n    pub fn old() {\n        let x = 1;\n"
                  + "    }\n    pub fn caller() {\n        Self::old();\n    }\n}\n")
        _ = self.commit_tip(ledger, {PARENT_FILE: method})
        rule = self.rule("names")
        ledger.ticket_add("4100", ticket_owner_id("judge"), "read", "names", "crates/alpha", [PARENT_FILE], [rule])
        ledger.ticket_assign("4100", "main")
        _ = ledger.ticket_base("4100")
        dependent = ledger.hold(rule, PARENT_FILE, 5, "let x = 1;", "restructure", "Parent::old", "Parent::new",
                                self.blob(rule), "4100").finding_id
        ledger.ticket_drop("4100")
        ledger.file_held(dependent, self.root / "decision.md")
        endpoint = self.built_finding(ledger, PARENT_FILE, "Self::old", "Self::new", line=8)
        _ = self.commit_tip(ledger, {PARENT_FILE: method.replace("old", "new")})
        before = ledger.declaration_reading((dependent,), lambda _: True)
        self.assertIsInstance(before.outcomes[0], style_ledger.DeclarationMoved)
        self.write(PARENT_FILE, method.replace("Parent", "Other"))
        checkpoint = self.commit("Change the endpoint owner")
        ticket = ledger.named_held([endpoint])[0].ticket
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE tickets SET checkpoint=? WHERE id=?", (checkpoint, ticket))
        after = ledger.declaration_reading((dependent,), lambda _: True)
        self.assertIsInstance(after.outcomes[0], style_ledger.DeclarationGoneFromFile)

    def test_footprints_change_with_source_inputs_and_ignore_reservations(self) -> None:
        ledger, _, finding = self.site_fixture(source="fn work() {}\n", line=1, before="work")
        finding = replace(finding, before="crate::work", after="crate::task")
        _ = self.commit_tip(ledger, {"docs/reference.md": "crate::work\n"})
        base = style_plan.NoUnitBranch()
        for change in ("initial", "busy", "recorded need", "tip"):
            with self.subTest(change=change):
                if change == "busy":
                    with closing(sqlite3.connect(ledger.database)) as connection, connection:
                        _ = connection.execute("UPDATE tickets SET reservation_phase='busy' WHERE id=?", (finding.ticket,))
                if change == "recorded need":
                    ledger.finding_need(finding.finding_id, self.sources[2])
                if change == "tip":
                    _ = self.commit_tip(ledger, {"docs/another.md": "work\n"})
                with self.ledger() as full, mock.patch.object(full, "_maintain_findings", False):
                    expected = style_plan.EditedFiles(self.repo, full, base).of(finding)
                with self.ledger() as maintained:
                    edits = style_plan.EditedFiles(self.repo, maintained, base)
                    with mock.patch.object(edits, "_computed_files", wraps=getattr(edits, "_computed_files")) as calculation:
                        self.assertEqual(edits.of(finding), expected)
                        if change == "busy":
                            calculation.assert_not_called()
                with self.ledger() as warm:
                    edits = style_plan.EditedFiles(self.repo, warm, base)
                    with mock.patch.object(edits, "_computed_files", wraps=getattr(edits, "_computed_files")) as reads:
                        self.assertEqual(edits.of(finding), expected)
                        self.assertEqual(edits.uncertain(finding), ())
                        reads.assert_not_called()
                self.assertIn("docs/reference.md", expected)
        alternate = replace(finding, finding_id="another-footprint")
        with self.ledger() as maintained:
            edits = style_plan.EditedFiles(self.repo, maintained, base)
            _ = edits.of(finding), edits.of(alternate)
        with self.ledger() as reopened:
            edits = style_plan.EditedFiles(self.repo, reopened, base)
            with (mock.patch.object(edits, "_computed_files", wraps=getattr(edits, "_computed_files")) as calculation,
                  mock.patch.object(style_ledger, "_git_bytes", wraps=getattr(style_ledger, "_git_bytes")) as reads):
                _ = edits.of(finding)
                calls = reads.call_count
                _ = edits.of(alternate)
                self.assertEqual(reads.call_count, calls)
                calculation.assert_not_called()

    def test_footprint_searches_store_each_domain_once(self) -> None:
        ledger, _, finding = self.site_fixture(source="fn work() {}\n", line=1, before="work")
        base = style_plan.NoUnitBranch()
        findings = tuple(replace(finding, finding_id=f"search-{index}", before=f"crate::word_{index}",
                                 after=f"crate::task_{index}") for index in range(6))

        def footprints(reader: style_ledger.Ledger) -> tuple[tuple[str, ...], ...]:
            edits = style_plan.EditedFiles(self.repo, reader, base)
            return tuple(edits.of(item) for item in findings)

        def expected() -> tuple[tuple[str, ...], ...]:
            with self.ledger() as full, mock.patch.object(full, "_maintain_findings", False):
                return footprints(full)

        def stored_rows() -> tuple[int, int, int]:
            with closing(sqlite3.connect(ledger.database)) as connection:
                keys = "(SELECT consumer_key FROM refill_findings WHERE finding_id LIKE 'search-%')"
                dependencies = cast(tuple[int], connection.execute(
                    "SELECT count(*) FROM refill_dependencies WHERE consumer_key IN " + keys).fetchone())[0]
                objects = cast(tuple[int], connection.execute(
                    "SELECT coalesce(sum(json_array_length(objects)),0) FROM refill_findings "
                    + "WHERE finding_id LIKE 'search-%'").fetchone())[0]
                groups = cast(tuple[int], connection.execute(
                    "SELECT count(*) FROM refill_inputs WHERE input_kind='object_group'").fetchone())[0]
            return dependencies, objects, groups

        measured: dict[int, tuple[int, int, int]] = {}
        added: dict[str, str | None] = {}
        for files in (4, 16):
            added.update({f"docs/scale_{index}.md": f"word_{index % 6} unrelated_{index}\n" for index in range(files)})
            _ = self.commit_tip(ledger, added)
            full = expected()
            with self.subTest(files=files), self.ledger() as maintained:
                with mock.patch.object(style_reader, "read_names", wraps=style_reader.read_names) as visits:
                    self.assertEqual(footprints(maintained), full)
                    blobs = {self.git("rev-parse", f"HEAD:{path}") for path in added}
                    requested = [blob for call in visits.call_args_list for blob in cast(tuple[str, ...], call.args[1]) if blob in blobs]
                    self.assertEqual(len(requested), len(set(requested)))
            with self.ledger() as warm:
                edits = style_plan.EditedFiles(self.repo, warm, base)
                with mock.patch.object(edits, "_computed_files", wraps=getattr(edits, "_computed_files")) as calculation:
                    self.assertEqual(tuple(edits.of(item) for item in findings), full)
                    calculation.assert_not_called()
            measured[files] = stored_rows()
        # Each finding keeps one reference to the domain, so its rows do not grow with the file count.
        self.assertEqual(measured[4][0], measured[16][0])
        self.assertEqual(measured[4][1], measured[16][1])

        tip = ledger.synced_commit()
        unmatched = self.git("rev-parse", f"{tip}:docs/scale_15.md")
        object_path = self.repo / ".git/objects" / unmatched[:2] / unmatched[2:]
        hidden = object_path.with_name(object_path.name + ".hidden")
        _ = object_path.rename(hidden)
        absent = replace(finding, finding_id="search-absent", before="crate::absent_word", after="crate::other")
        try:
            # Like git grep, a missing blob fails a search only when no other blob matches.
            with self.subTest(missing_object="unmatched domain blob"):
                full = expected()
                with self.ledger() as reader:
                    self.assertEqual(footprints(reader), full)
            for maintained in (False, True):
                with self.subTest(missing_object="no match", maintained=maintained), self.ledger() as reader:
                    with mock.patch.object(reader, "_maintain_findings", maintained):
                        with self.assertRaises(style_ledger.GitReadFailed):
                            _ = style_plan.EditedFiles(self.repo, reader, base).of(absent)
        finally:
            _ = hidden.rename(object_path)

        with self.subTest(change="locale"), mock.patch.dict("os.environ", {"LC_ALL": "C"}):
            full = expected()
            with self.ledger() as maintained:
                edits = style_plan.EditedFiles(self.repo, maintained, base)
                with mock.patch.object(edits, "_computed_files", wraps=getattr(edits, "_computed_files")) as calculation:
                    self.assertEqual(tuple(edits.of(item) for item in findings), full)
                    self.assertEqual(calculation.call_count, len(findings))

        with self.subTest(change="matched blob added and removed"):
            _ = self.commit_tip(ledger, {"docs/scale_3.md": "unrelated\n", "docs/late.md": "word_0 word_5\n"})
            self.assertEqual(footprints(ledger), expected())
            with self.ledger() as warm:
                self.assertEqual(footprints(warm), expected())

        with self.subTest(change="tip rewind"):
            ledger.set_tip(tip)
            with self.ledger() as rewound:
                self.assertEqual(footprints(rewound), expected())

        with self.subTest(change="source version"):
            with closing(sqlite3.connect(ledger.database)) as connection, connection:
                _ = connection.execute("UPDATE tickets SET updated_at='changed source' WHERE id=?", (finding.ticket,))
            with self.ledger() as changed:
                self.assertEqual(footprints(changed), expected())

    def test_word_index_keeps_git_word_and_markdown_behavior(self) -> None:
        for path, source in (("docs/words.md", "work working café caféine 引数 引数値\n"),
                             (self.sources[0], "fn work() {} // café 引数\n"),
                             (self.sources[1], "fn working() {}\n")):
            self.write(path, source)
        tip = self.commit("Word references")
        for line_numbers in (True, False):
            _ = self.git("config", "grep.lineNumber", str(line_numbers).lower())
            for word in ("work", "working", "café", "caféine", "引数", "path"):
                with self.subTest(word=word), self.ledger() as ledger:
                    expected = tuple(line.split(":", 1)[1] for line in self.git(
                        "grep", "-l", "-w", "-F", "-e", word, tip, "--", "*.rs", "*.md").splitlines()) if word != "path" else ()
                    observation = cast(Callable[[], AbstractContextManager[None]], getattr(ledger, "_finding_observation"))
                    with observation():
                        self.assertEqual(ledger.files_naming(tip, word, ("*.rs", "*.md")), expected)
                        with mock.patch.object(style_ledger, "_git_bytes", wraps=getattr(style_ledger, "_git_bytes")) as reads:
                            self.assertEqual(ledger.files_naming(tip, word, ("*.rs", "*.md")), expected)
                            self.assertFalse(any("grep" in call.args for call in reads.call_args_list))
        _ = self.git("config", "core.fsync", "unknown-component")
        self.write("docs/warnings.md", "reviewer r#type\n")
        self.write("docs/empty-warning.md", "")
        warning_tip = self.commit("Search with a Git configuration warning")
        for maintained in (False, True):
            for word, expected in (("reviewer", ("docs/warnings.md",)), ("absent_warning_word", ()),
                                   ("r#type", ("docs/warnings.md",)), ("r#missing", ())):
                with self.subTest(warning=True, maintained=maintained, word=word), self.ledger() as ledger:
                    with mock.patch.object(ledger, "_maintain_findings", maintained):
                        observation = cast(Callable[[], AbstractContextManager[None]], getattr(ledger, "_finding_observation"))
                        with observation():
                            self.assertEqual(ledger.files_naming(warning_tip, word, ("*.rs", "*.md")), expected)
        with self.ledger() as ledger:
            decode = cast(Callable[[str], object], getattr(ledger, "_decode_finding_proof"))
            values = (style_ledger.NeedsJudgment("unknown"), Path("café.md"), frozenset({"file.rs"}))
            self.assertEqual(decode(encode_proof(values)), values)


if __name__ == "__main__":
    _ = unittest.main()
