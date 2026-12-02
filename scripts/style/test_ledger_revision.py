"""The stored ledger version changes on every write that `cargo style` can read."""

from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from typing import cast

from scripts.style import style_ledger


def apply(connection: sqlite3.Connection, migration: str) -> None:
    """Run one migration, split into statements as `Ledger` splits it."""
    statement = ""
    for fragment in migration.split(";"):
        statement += fragment + ";"
        if sqlite3.complete_statement(statement):
            if statement.strip("; \n"):
                _ = connection.execute(statement)
            statement = ""


def migrated(last: int) -> sqlite3.Connection:
    """A memory database with each migration up to `last`."""
    connection = sqlite3.connect(":memory:")
    for number, migration in sorted(style_ledger.MIGRATIONS.items()):
        if number <= last:
            apply(connection, migration)
    return connection


def names(connection: sqlite3.Connection, kind: str) -> set[str]:
    rows = cast(list[tuple[str]], connection.execute("SELECT name FROM sqlite_master WHERE type=?", (kind,)).fetchall())
    return {name for (name,) in rows}


def revision(connection: sqlite3.Connection) -> int:
    row = cast(tuple[int] | None, connection.execute("SELECT revision FROM ledger_revision WHERE id=1").fetchone())
    assert row is not None
    return row[0]


class LedgerRevisionTests(unittest.TestCase):
    def test_every_read_table_has_its_three_triggers(self) -> None:
        with closing(migrated(max(style_ledger.MIGRATIONS))) as connection:
            tables = names(connection, "table")
            triggers = names(connection, "trigger")
        covered = {table for table in tables
                   if not table.startswith(style_ledger.LEDGER_REVISION_EXEMPT_PREFIX)
                   and table not in style_ledger.LEDGER_REVISION_EXEMPT_TABLES}
        self.assertEqual(covered, set(style_ledger.LEDGER_REVISION_TABLES))
        missing = sorted(f"ledger_revision_{table}_{event}" for table in covered
                         for event in ("insert", "update", "delete")
                         if f"ledger_revision_{table}_{event}" not in triggers)
        self.assertEqual(missing, [])

    def test_a_ledger_at_schema_51_gets_one_non_negative_revision(self) -> None:
        with closing(migrated(51)) as connection:
            _ = connection.execute("INSERT INTO fold_withdrawals VALUES ('kept', 'then')")
            apply(connection, style_ledger.MIGRATIONS[52])
            self.assertGreaterEqual(revision(connection), 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM ledger_revision").fetchone(), (1,))

    def test_each_write_changes_the_revision_and_a_memo_write_does_not(self) -> None:
        with closing(migrated(max(style_ledger.MIGRATIONS))) as connection:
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
