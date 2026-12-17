"""Check the List history move in a private home directory."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from typing import override
from zipfile import ZipFile

from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_exchange as ex, list_records, staff, the_list
from scripts.review_links import move_question_history as history
from scripts.review_links.test_answer_sources import KEEPER, MEMBERS, OWNER


class MoveTests(TestCase):
    home: Path = Path()
    output: Path = Path()
    item: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.home = root / "copy"
        self.output = root / "result"
        settings = root / "config"
        settings.mkdir()
        for name in ("production", "review_links", "the_list", "statusline"):
            _ = write_config_fixture(settings / f"{name}.conf")
        _ = write_config_fixture(settings / "console.conf", f"page.list.owner={KEEPER.id}\n")
        (settings / "producer_map.conf").touch()
        staff_file = self.write(".local/state/staff/staff.json",
                                json.dumps({"schema": 1, "rows": [row.to_json() for row in MEMBERS.rows]}))
        self.enterContext(patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.home / history.STATE),
            "REVIEW_LINKS_ROOT": str(self.home / history.REVIEW), "USER_ZONE": "UTC", "CONF_DIR": str(settings),
            "STAFF_FILE": str(staff_file)}))
        self.item = self.add("First")

    def write(self, name: str, value: str) -> Path:
        path = self.home / name
        path.parent.mkdir(exist_ok=True, parents=True)
        _ = path.write_text(value)
        return path

    def add(self, title: str) -> Path:
        row = the_list.add(KEEPER.id, title, owner=OWNER.id, source="test", changes={})
        return list_records.item_store(KEEPER.id).path(row.id)

    def link(self, path: Path, key: str) -> None:
        store = list_records.item_store(KEEPER.id)
        fields, body = store.read(path.stem)
        fields["reviews"] = json.dumps([key])
        store.write(path.stem, fields, body)

    def note(self, folder: Path, name: str) -> Path:
        entry = {"text": "Choose a plan", "question": "Which plan?", "asked_by": OWNER.id,
                 "since": "2026-11-24T13:00+00:00", "review_id": "Q19"}
        return self.write(str(folder / name), f"""---
record_type: question
status: open
production_id: {OWNER.id}
asked_by: {OWNER.id}
registration: {json.dumps(entry)}
---
""")

    def test_staff_note_logs_and_missing_vault_destination(self) -> None:
        path = self.note(history.STATE / OWNER.id / "questions", "question-example.md")
        missing = self.note(history.VAULT, "question-other.md")
        key = f"question/{OWNER.id}/{path.name}"
        self.link(self.item, key)
        _ = self.write(str(history.ASKS), json.dumps({"text": f"reply --item {key} --text words"}))
        for kind in ("history", "answered"):
            _ = self.write(f"{history.STATE}/outstanding/{OWNER.id}.{kind}.jsonl",
                           json.dumps({"text": "Choose a plan", "question": "Which plan?"}))
        before = self.item.read_bytes()
        result = history.move(self.home, self.output)
        self.assertEqual(result.failures, {})
        self.assertEqual(result.counts["moved"], 4)
        self.assertEqual(set(result.missing), {result.name(missing)})
        with ZipFile(self.output / "history.zip") as archive:
            self.assertEqual(archive.read(result.name(path)), path.read_bytes())
            self.assertEqual(archive.read(result.name(self.item)), before)
        item = list_records.load(KEEPER.id, self.item.stem)
        assert item.conversation is not None
        self.assertEqual(item.conversation.messages[0].words, "Which plan?")
        self.assertEqual(len(history.read(item.question_history)), 4)

    def test_picture_and_pending_delivery_merge_once(self) -> None:
        image = "123456abcdef"
        folder = f"{history.REVIEW}/images/{image}"
        question = {"question_id": "Q1", "words": "Any changes?", "asked_at": "2026-11-24T15:00+00:00", "answer": None}
        path = self.write(folder + "/.review-link-image.json", json.dumps({"id": image, "owner": OWNER.id,
            "list_keeper": KEEPER.id, "list_item": self.item.stem, "questions": [question]}))
        _ = self.write(str(history.REVIEW / ".review-link-delivery-one"), json.dumps({"question_attempt": {
            "source": {"question_id": "Q1", "item_id": image, "path": str(path), "words": question["words"]},
            "recipient_id": OWNER.id, "message_id": "original", "state": "unknown"}}))
        result = history.move(self.home, self.output)
        self.assertEqual(result.failures, {})
        data = self.item.read_bytes()
        repeat = history.move(self.home, self.output)
        self.assertEqual(repeat.failures, {})
        self.assertEqual(repeat.counts["items_written"], 0)
        self.assertEqual(self.item.read_bytes(), data)
        row = list_records.load(KEEPER.id, self.item.stem)
        assert row.conversation is not None
        message, = row.conversation.messages
        self.assertEqual(message.intent, ex.SendIntent(OWNER.id, "original"))
        self.assertEqual(row.conversation.turn, OWNER.id)

    def test_failure_after_one_write_resumes_from_the_same_archive(self) -> None:
        other = self.add("Second")
        for path in (self.item, other):
            _ = self.write(str(history.REVIEW / (".review-link-delivery-" + path.stem)),
                           json.dumps({"user_answer": {"source": str(path), "answer": "Plan A"}}))
        original = the_list.save_question_history

        def save(keeper: staff.StaffId, before: list_records.ListItem, data: str,
                 messages: tuple[ex.Message, ...], origin: ex.ConversationOrigin, cancelled: frozenset[str]) -> None:
            if before.id == other.stem:
                raise OSError("Write failed")
            original(keeper, before, data, messages, origin, cancelled)

        with patch.object(the_list, "save_question_history", save):
            result = history.move(self.home, self.output)
        self.assertEqual(len(result.failures), 1)
        archive = (self.output / "history.zip").read_bytes()
        retry = history.move(self.home, self.output)
        self.assertEqual(retry.failures, {})
        self.assertEqual(retry.counts["items_written"], 1)
        self.assertEqual((self.output / "history.zip").read_bytes(), archive)

    def test_vault_note_merges_with_an_answered_list_question(self) -> None:
        path = self.note(history.VAULT, "question-legacy.md")
        self.link(self.item, f"question/{OWNER.id}/{path.name}")
        store = list_records.item_store(KEEPER.id)
        fields, body = store.read(self.item.stem)
        fields["questions"] = json.dumps([{"question_id": "Q1", "words": "When?",
            "asked_at": "2026-11-25T13:00+00:00", "recipient": OWNER.id,
            "answer": {"text": "Today.", "answered_at": "2026-11-25T14:00+00:00"}}])
        store.write(self.item.stem, fields, body)
        before = list_records.load(KEEPER.id, self.item.stem)
        result = history.move(self.home, self.output)
        self.assertEqual(result.failures, {})
        self.assertEqual(result.counts["merged"], 1)
        after = list_records.load(KEEPER.id, self.item.stem)
        self.assertEqual(list_records.unread_answer_ids(before), list_records.unread_answer_ids(after))
        assert after.conversation is not None
        self.assertEqual([m.words for m in after.conversation.messages], ["Which plan?", "When?", "Today."])
        self.assertEqual(after.conversation.replies()["Q1"].words, "Today.")
        self.assertEqual(after.questions, before.questions)

    def test_two_destinations_leave_the_source_unassigned(self) -> None:
        path = self.note(history.VAULT, "question-conflict.md")
        for item in (self.item, self.add("Other")):
            self.link(item, f"question/{OWNER.id}/{path.name}")
        before = self.item.read_bytes()
        result = history.move(self.home, self.output)
        self.assertIn("conflicting", result.missing[result.name(path)])
        self.assertEqual(self.item.read_bytes(), before)

    def test_live_root_requires_the_flag(self) -> None:
        with patch.object(Path, "home", return_value=self.home), self.assertRaisesRegex(ValueError, "--live"):
            _ = history.move(self.home, self.output)
        self.assertFalse(self.output.exists())
