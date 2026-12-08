"""Test which ledger rows affect selection comparison."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.style.style_selection_compare_support import SelectionEffects, differences, ledger_rows


class LedgerComparisonTests(unittest.TestCase):
    def ledger_differences_after(self, statement: str) -> list[str]:
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "ledger.sqlite"
            with closing(sqlite3.connect(database)) as connection:
                _ = connection.executescript("""
                    CREATE TABLE refill_dependencies (consumer_table TEXT NOT NULL, consumer_key TEXT, source_kind TEXT);
                    CREATE TABLE refill_findings (consumer_key TEXT, result TEXT);
                    CREATE TABLE refill_inputs (input_identity TEXT, result TEXT);
                    CREATE TABLE held_findings (finding_id TEXT, state TEXT);
                    INSERT INTO held_findings VALUES ('finding', 'held');
                """)
                before = ledger_rows(database)
                with connection:
                    _ = connection.execute(statement)
                after = ledger_rows(database)
        return list(differences(SelectionEffects(0, "", "", before, {}), SelectionEffects(0, "", "", after, {})))

    def test_python_memos_and_their_dependencies_compare_equal(self) -> None:
        for statement in (
            "INSERT INTO refill_findings VALUES ('finding', 'proof')",
            "INSERT INTO refill_inputs VALUES ('scope', 'true')",
            "INSERT INTO refill_dependencies VALUES ('refill_findings', 'finding', 'held_findings')",
            "INSERT INTO refill_dependencies VALUES ('refill_cells', 'cell', 'judgments')",
        ):
            with self.subTest(statement=statement):
                self.assertEqual(self.ledger_differences_after(statement), [])

    def test_candidate_dependencies_and_held_findings_remain_comparable(self) -> None:
        for table, statement in (
            ("refill_dependencies", "INSERT INTO refill_dependencies VALUES ('refill_candidates', 'candidate', 'refill_findings')"),
            ("held_findings", "UPDATE held_findings SET state='followed' WHERE finding_id='finding'"),
        ):
            with self.subTest(table=table):
                change, = self.ledger_differences_after(statement)
                self.assertEqual(change.splitlines()[0], f"table {table}")
