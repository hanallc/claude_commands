"""Test the question plan and the history that the List keeps."""
from __future__ import annotations

import os
from dataclasses import replace
from unittest.mock import patch

from scripts.production import family_move, list_exchange, list_records, list_settings, record_store, the_list, update_registration
from scripts.production.list_settings import Family, Route
from scripts.review_links.list_page_test_support import DWIGHT, MORTY, NOW, ListPageFixture


class FamilyMoveTests(ListPageFixture):
    def test_plan_keeps_unnumbered_files_and_saves_only_missing_history(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        folder = record_store.default_question_folder(MORTY.id)
        folder.mkdir(parents=True, exist_ok=True)
        fields = update_registration.OutstandingItem(
            since="2026-11-09T10:05+07:00", text="Choose a layout", question="Which layout?", asked_by=DWIGHT.id)
        record = update_registration.QuestionRecord(folder / "question-layout.md", MORTY.id, DWIGHT.id, fields, "closed")
        update_registration.write_question_record(record)
        stored = replace(record, path=folder / "question-stored.md")
        update_registration.write_question_record(stored)
        key = update_registration.staff_question_source_key(record)
        item = self.add("Choose a layout")
        before = the_list.link(MORTY.id, item.id, (key,), source="nate")
        # Older items such as L660 have no marks field.
        store = list_records.item_store(MORTY.id)
        original, body = store.read(item.id)
        del original["marks"]
        store.write(item.id, original, body)
        family = Family.QUESTIONS
        plan = family_move.make_plan(family)
        self.assertEqual({row["key"]: row["item"] for row in plan.records},
                         {key: item.id, update_registration.staff_question_source_key(stored): family_move.STORED})
        family_move.write_plan(plan)
        pending = family_move.missing_words(family_move.read_plan(family))
        self.assertEqual(list(pending), [item.id])
        the_list.save_moved_history(plan.keeper, item.id, pending[item.id])
        after = list_records.load(plan.keeper, item.id)
        exchange, = after.filed_exchanges
        self.assertEqual((exchange.source_key, exchange.question), (key, "Which layout?"))
        self.assertEqual(after, replace(before, filed_exchanges=(exchange,)))
        closed = replace(exchange, answer=list_exchange.QuestionWithoutAnswer.CLOSED)
        answered = replace(exchange, answerer=MORTY.id,
                           answer=list_exchange.ExchangeAnswer("Use columns.", NOW, list_exchange.AnswerRead.READ))
        for reason, source, held in (
                ("open instead of closed", closed, replace(closed, answer=list_exchange.QuestionWithoutAnswer.OPEN)),
                ("wrong reply author", answered, replace(answered, answerer=DWIGHT.id))):
            with self.subTest(reason=reason):
                stale = replace(after, filed_exchanges=(held,))
                self.assertEqual(family_move.missing_history(stale, the_list.MovedQuestion((source,))), (source,))
        fields_after, body_after = store.read(item.id)
        del fields_after["filed_exchanges"]
        self.assertEqual((fields_after, body_after), (original, body))
        self.assertEqual(family_move.missing_words(plan), {})
        list_settings.write_routes(list_records.folder(plan.keeper), {family: Route.MOVED})
        for line in family_move.check(family):
            self.assertTrue(line.passed, line)
        stored.path.unlink()
        self.assertEqual([line.name for line in family_move.check(family) if not line.passed], ["source count"])
