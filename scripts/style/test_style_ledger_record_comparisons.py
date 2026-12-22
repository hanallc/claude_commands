"""Compare the ledger decisions that select and record work."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from typing import cast, final
from unittest import mock

from scripts.style import style_ledger
from scripts.style.ledger_test_support import LedgerTestCase


@final
class RecordComparisons(LedgerTestCase):
    def test_build_inputs(self) -> None:
        seed, _, _, ids, checkpoint = self.checkpointed_decision_ticket()
        reading = style_ledger.ReadByPerson("ana")

        def build(copy: style_ledger.Ledger) -> object:
            with self.assertRaisesRegex(style_ledger.LedgerError, "still holds") as single:
                copy.mark_built(ids[0])
            with self.assertRaisesRegex(style_ledger.LedgerError, "still holds") as batch:
                _ = copy.mark_built_at_merge(ids, checkpoint, reading)
            with closing(sqlite3.connect(copy.database)) as db, db:
                _ = db.execute("UPDATE tickets SET state='merged' WHERE id='1'")
            copy.mark_built(ids[0])
            copy.mark_built(ids[0])
            result = copy.mark_built_at_merge(ids[1:], checkpoint, reading)
            return str(single.exception), str(batch.exception), result, copy.named_held(ids)

        self.compare_ticket_writers(seed, ("build-change", "build-change"), build,
                                    proves=("decide-build-inputs/mark_built", "decide-build-inputs/mark_built_at_merge"))

        def refused(copy: style_ledger.Ledger) -> str:
            copy.mark_built(ids[0])
            return "accepted"

        decide = cast(Callable[..., object], getattr(style_ledger, "_decision"))

        def change(writer: object, action: str, *inputs: object) -> object:
            if action == "build-inputs":
                with self.assertRaises(style_ledger.LedgerError):
                    _ = decide(writer, action, *inputs)
                return {"effects": []}
            return decide(writer, action, *inputs)

        with mock.patch.object(style_ledger, "_decision", change), self.assertRaisesRegex(AssertionError, "accepted"):
            self.compare_ticket_writers(seed, (), refused, read_only=True, proves=("decide-build-inputs/mark_built",))

    def test_build_rollback(self) -> None:
        seed, _, _, ids, checkpoint = self.checkpointed_decision_ticket()
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET state='merged' WHERE id='1'")
            _ = db.execute("""
                CREATE TRIGGER refuse_second BEFORE UPDATE OF state ON held_findings
                WHEN NEW.state='built' AND EXISTS(SELECT 1 FROM held_findings WHERE state='built')
                BEGIN SELECT RAISE(ABORT,'second build refused'); END
            """)

        def rollback(copy: style_ledger.Ledger) -> object:
            before = self.ledger_contents(copy)
            with self.assertRaisesRegex((sqlite3.Error, style_ledger.LedgerError), "second build refused") as refused:
                _ = copy.mark_built_at_merge(ids, checkpoint, style_ledger.NotReadByPerson())
            self.assertEqual(self.ledger_contents(copy), before)
            return str(refused.exception), copy.named_held(ids)

        self.compare_ticket_writers(seed, ("build-change",), rollback, read_only=True,
                                    proves=("decide-build-inputs/mark_built_at_merge", "build-change/built"))
