"""Test the move plan and the history that the List keeps."""
from __future__ import annotations

import os
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission, list_stop
from scripts.list_stop.proof import Proof
from scripts.production import family_move, family_move_proof, list_exchange, list_records, list_settings
from scripts.production import record_store, staff, the_list, update_registration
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
        pending[item.id].save()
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

    def test_shared_file_move_restores_then_keeps_both_rows_on_one_item(self) -> None:
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "REVIEW_LINKS_HOST": "127.0.0.1"}))
        _ = write_config_fixture(self.root / "config/list_stop.conf", (
            f"drain_limit_seconds=1\nwait_poll_seconds=0.02\nbackup_folder={self.root / 'backups'}\n"
            f"store.list={self.root / 'state'}\nleave_out.list=*.lock list-stop.json\n"))
        admission.prepare()
        source = self.root / ".local/state/nightly-review/ledger.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        _ = source.write_text("- Alpha\n- Beta\n")
        keys = (f"efficiency/{source}/0", f"efficiency/{source}/1")
        item = self.add("Keep both notes")
        before = the_list.link(MORTY.id, item.id, keys, source="nate")

        def line(key: str, path: Path) -> str:
            return path.read_text().splitlines()[int(key.rsplit("/", 1)[1])]

        def read(context: family_move.MoveContext) -> tuple[str, ...]:
            row = context.planned
            return (line(row["key"], Path(row["path"])),)

        def compare(context: family_move.MoveContext, notes: tuple[str, ...]) -> family_move.Comparison[tuple[str, ...]]:
            if notes[0] in context.item.latest_status.splitlines():
                return family_move.Comparison(family_move.HistoryComplete.MATCH)
            return family_move.Comparison(notes)

        def save(keeper: staff.StaffId, identity: str, notes: tuple[str, ...]) -> None:
            _ = the_list.update(keeper, identity, {"latest_status": "\n".join(notes)}, source="nate")

        def change_source(row: family_move.PlannedRecord) -> None:
            old = line(row["key"], source)
            _ = source.write_text(source.read_text().replace(old, "- Gamma"))

        family = Family.EFFICIENCY
        steps = family_move.FamilyMove(
            records=lambda: ((key, source, False) for key in keys),
            digest=lambda key, path: sha256(line(key, path).encode()).hexdigest(),
            read=read, compare=compare, join=lambda first, second: first + second, save=save,
            describe=lambda notes: f"{len(notes)} notes", change_source=change_source,
            change_history=lambda keeper, identity: save(keeper, identity, ("Changed",)))
        self.enterContext(patch.dict(family_move.FAMILY_MOVES, {family: steps}))
        with patch.object(os, "kill", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            family_move_proof.die(family)
        self.assertEqual(list_records.load(MORTY.id, item.id), before)
        self.assertFalse(list_settings.is_moved(family))
        self.assertTrue(family_move.move(family))
        self.assertEqual(list_stop.main(["release"]), 0)
        self.assertEqual(list_records.load(MORTY.id, item.id).latest_status, "- Alpha\n- Beta")
        proof = Proof()
        family_move_proof.faults(family, proof)
        self.assertTrue(proof.passed)
        change_source(family_move.read_plan(family).records[1])
        checks = {line.name: line for line in family_move.check(family)}
        self.assertEqual(str(checks["number link check"]), "number link check: 0, expected 0: PASS")
        for name in ("source count", "history check"):
            self.assertEqual(checks[name].found, 1)
            fault, = checks[name].faults
            self.assertTrue(fault.startswith(keys[1]), fault)
