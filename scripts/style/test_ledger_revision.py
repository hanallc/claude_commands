"""The stored ledger version changes on every write that `cargo style` can read."""

from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from typing import cast, final

from scripts.style import style_ledger
from scripts.style.ledger_migrations_test_support import MIGRATIONS
from scripts.style.ledger_test_support import LedgerTestCase

LEDGER_REVISION_EXEMPT_PREFIX = "refill_"
LEDGER_REVISION_EXEMPT_TABLES = ("schema_version", "ledger_revision")
# Every other table. A new table adds its triggers in its own migration.
LEDGER_REVISION_TABLES = (
    "blocked_finding_needs", "bulk_refusals", "bulk_workspace_tickets", "finding_needs", "fold_withdrawals",
    "handoffs", "held_cell_corrections", "held_findings", "invalidated_held_judgments", "judgments", "lint_runs",
    "listed_rules", "listed_sites", "processed_tips", "reconciliation", "rename_dispositions",
    "rename_gate_refusals", "rename_outer_binding_blocks", "rule_body_withdrawals", "rule_candidates",
    "rule_generations", "rule_texts", "sync", "sync_waits", "ticket_batch_owners", "ticket_counter",
    "ticket_finding_yields", "ticket_predecessors", "ticket_proposals", "ticket_publications",
    "ticket_reservations", "ticket_widened_paths", "ticket_yields", "tickets",
)


def names(connection: sqlite3.Connection, kind: str) -> set[str]:
    rows = cast(list[tuple[str]], connection.execute("SELECT name FROM sqlite_master WHERE type=?", (kind,)).fetchall())
    return {name for (name,) in rows}


def revision(connection: sqlite3.Connection) -> int:
    row = cast(tuple[int] | None, connection.execute("SELECT revision FROM ledger_revision WHERE id=1").fetchone())
    assert row is not None
    return row[0]


@final
class LedgerRevisionTests(LedgerTestCase):
    def test_every_read_table_has_its_three_triggers(self) -> None:
        with closing(sqlite3.connect(self.ledger().database)) as connection:
            tables = names(connection, "table")
            triggers = names(connection, "trigger")
        covered = {table for table in tables
                   if not table.startswith(LEDGER_REVISION_EXEMPT_PREFIX)
                   and table not in LEDGER_REVISION_EXEMPT_TABLES}
        self.assertEqual(covered, set(LEDGER_REVISION_TABLES))
        self.assertEqual({trigger for trigger in triggers if trigger.startswith("ledger_revision_")},
                         {f"ledger_revision_{table}_{event}" for table in covered
                          for event in ("insert", "update", "delete")})

    def test_a_ledger_at_schema_51_gets_one_non_negative_revision(self) -> None:
        database = self.root / "schema-51.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            for number, migration in sorted(MIGRATIONS.items()):
                if number <= 51:
                    _ = connection.executescript(migration)
            _ = connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
            _ = connection.execute("INSERT INTO schema_version VALUES (51)")
            _ = connection.execute("INSERT INTO fold_withdrawals VALUES ('kept', 'then')")
            connection.commit()
            self.assertNotIn("ledger_revision", names(connection, "table"))
        with style_ledger.Ledger(self.repo, database) as ledger:
            opened = ledger.revision()
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchall(), [(max(MIGRATIONS),)])
            self.assertEqual(connection.execute("SELECT * FROM fold_withdrawals").fetchall(), [("kept", "then")])
            self.assertEqual(connection.execute("SELECT id,revision FROM ledger_revision").fetchall(), [(1, opened)])
        self.assertGreaterEqual(opened, 0)

    def test_each_write_changes_the_revision_and_a_memo_write_does_not(self) -> None:
        with closing(sqlite3.connect(self.ledger().database)) as connection:
            start = revision(connection)
            _ = connection.execute("INSERT INTO fold_withdrawals VALUES ('finding', 'then')")
            inserted = revision(connection)
            _ = connection.execute("UPDATE fold_withdrawals SET unfolded_at='now'")
            updated = revision(connection)
            _ = connection.execute("DELETE FROM fold_withdrawals")
            deleted = revision(connection)
            _ = connection.execute("INSERT INTO refill_tables VALUES ('memo', 0, 0)")
            self.assertEqual(len({start, inserted, updated, deleted}), 4)
            self.assertEqual(revision(connection), deleted)
            self.assertGreaterEqual(min(start, inserted, updated, deleted), 0)


if __name__ == "__main__":
    _ = unittest.main()
