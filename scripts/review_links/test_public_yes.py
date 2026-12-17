"""Test the saved yes for new public Hana names (Lists 2968 and 3007)."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import io
import json
import os
from pathlib import Path
import pwd
from contextlib import redirect_stderr, redirect_stdout
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast, override
from unittest import TestCase
from unittest.mock import patch

from scripts.lib import prompt_ledger
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_exchange, list_records, record_store, staff, the_list
from scripts.review_links import image_store, public_item_approvals, public_yes, question_record
from scripts.review_links.review_events import ReviewLog, encode

SESSION = "0f1e2d3c-4b5a-4968-8776-655443322110"
NAME = "hana_conduit struct CableSettled"
METHOD = "hana_conduit method CableSettled::settle"
SHOWN = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
KEEPER = staff.StaffRow(staff.StaffId("b4fa4921-ac38-4516-ac9d-c4a0478aca47"), "producer", "fixture-keeper",
                        staff.StaffRoot(), current_session=staff.StaffId("ed841238-6636-42b1-b2b7-d68ae37f45fc"))
ASKER = staff.StaffRow(staff.StaffId("c5fb5a32-bd49-4627-bd5a-d5b1589bdb58"), "showrunner", "fixture-asker",
                       staff.StaffRoot(), current_session=staff.StaffId("c5fb5a32-bd49-4627-bd5a-d5b1589bdb58"))
PICTURE = "00000000000a"
OTHER_PICTURE = "00000000000b"


class PublicYesTests(TestCase):
    root: Path = Path()
    transcript: Path = Path()
    rows: list[dict[str, object]] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        config = self.root / "config"
        _ = write_config_fixture(config / "prompt_ledger.conf", f"directory={self.root / 'ledger'}\nmatch_seconds=10\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(config), "HOME": str(self.root), "REVIEW_LINKS_ROOT": str(self.root / "review"),
            "CLAUDE_CODE_SESSION_ID": SESSION})))
        _ = self.enterContext(patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.root))))
        self.transcript = self.root / ".claude7" / "projects" / "hanadocs" / f"{SESSION}.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.rows = []

    def show(self, text: str, moment: datetime) -> None:
        self.rows.append({"type": "assistant", "timestamp": moment.isoformat(),
                          "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
        self.save()

    def typed(self, words: str, moment: datetime, *, recorded: bool = True) -> None:
        self.rows.append({"type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
                          "timestamp": moment.isoformat(), "message": {"role": "user", "content": words}})
        self.save()
        if recorded:
            prompt_ledger.append(SESSION, words, moment)

    def save(self) -> None:
        _ = self.transcript.write_text("".join(json.dumps(row) + "\n" for row in self.rows), encoding="utf-8")

    def names_file(self, *names: str) -> Path:
        path = self.root / "names.txt"
        _ = path.write_text("".join(name + "\n" for name in names), encoding="utf-8")
        return path

    def run_record(self, *names: str, at: str = "", source: str = "") -> tuple[int, str]:
        arguments = ["record", "--names-file", str(self.names_file(*names)), *(("--at", at) if at else ()),
                     *(("--source", source) if source else ())]
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = public_yes.main(arguments)
        return code, output.getvalue() + errors.getvalue()

    def test_a_clear_yes_for_the_names_on_the_screen_approves_them(self) -> None:
        self.show(f"Item 3 adds {NAME} and {METHOD}. Approve?", SHOWN)
        self.typed("Yes, CableSettled is fine", SHOWN + timedelta(minutes=1))
        code, text = self.run_record(NAME, METHOD)
        self.assertEqual(code, 0, text)
        self.assertEqual(public_yes.approved_names({NAME, METHOD, "hana_conduit struct Other"}), {NAME, METHOD})

    def test_the_check_reads_a_typed_yes_beside_the_studio_go(self) -> None:
        self.show(f"Item 3 adds {NAME}.", SHOWN)
        self.typed("approve", SHOWN + timedelta(minutes=1))
        self.assertEqual(self.run_record(NAME)[0], 0)
        self.assertEqual(public_item_approvals._approved_names([{NAME}]), {NAME})  # pyright: ignore[reportPrivateUsage]

    def test_a_part_yes_or_unclear_words_make_no_record(self) -> None:
        self.show(f"Item 3 adds {NAME}.", SHOWN)
        for minute, words in enumerate(("Yes, but rename it", "hmm", "is this needed?"), start=1):
            with self.subTest(words=words):
                self.typed(words, SHOWN + timedelta(minutes=minute))
                code, text = self.run_record(NAME)
                self.assertEqual(code, 1)
                self.assertIn(public_yes.ASK_AGAIN, text)
                self.assertIn(repr(words), text)
        self.assertEqual(list((self.root / "review").glob("**/*.json")), [])

    def test_a_question_or_a_review_word_without_a_question_mark_is_not_a_yes(self) -> None:
        self.show(f"Item 3 adds {NAME}.", SHOWN)
        for minute, words in enumerate(("okay - so what's your concern - state it simply", "sure - what does this mean",
                                        "good question", "ok next"), start=1):
            with self.subTest(words=words):
                self.typed(words, SHOWN + timedelta(minutes=minute))
                code, text = self.run_record(NAME)
                self.assertEqual(code, 1)
                self.assertIn(repr(words), text)
        self.assertEqual(list((self.root / "review").glob("**/*.json")), [])

    def test_one_clear_yes_line_is_a_yes_and_a_part_word_in_any_line_refuses(self) -> None:
        self.show(f"Item 3 adds {NAME}.", SHOWN)
        yes = ("the cable items are approved\nshould we be doing this as a slide as you're showing or should we give it "
               + "a named type? i do like that we batch them.")
        self.assertEqual(public_yes.words_problem(yes), "")
        for words in ("yes\nbut rename it", "approved - should it be named CableSettled"):
            with self.subTest(words=words):
                self.assertNotEqual(public_yes.words_problem(words), "")
        self.typed(yes, SHOWN + timedelta(minutes=1))
        code, text = self.run_record(NAME)
        self.assertEqual(code, 0, text)

    def test_the_screen_reaches_back_over_a_question_to_the_names(self) -> None:
        self.show(f"Item 3 adds {NAME} and {METHOD}.", SHOWN)
        self.typed("what does this mean: settle", SHOWN + timedelta(minutes=1))
        self.show("It ends the cable motion.\nThe cable then holds its place.", SHOWN + timedelta(minutes=2))
        self.typed("ok, approved", SHOWN + timedelta(minutes=3))
        code, text = self.run_record(NAME, METHOD)
        self.assertEqual(code, 0, text)
        self.assertEqual(public_yes.approved_names({NAME, METHOD}), {NAME, METHOD})

    def test_a_peer_message_or_an_unrecorded_prompt_is_not_a_yes(self) -> None:
        self.show(f"Item 3 adds {NAME}.", SHOWN)
        self.rows.append({"type": "user", "timestamp": (SHOWN + timedelta(minutes=1)).isoformat(),
                          "message": {"role": "user", "content": "Another Claude session sent a message: yes"}})
        self.typed("yes", SHOWN + timedelta(minutes=2), recorded=False)
        code, text = self.run_record(NAME)
        self.assertEqual(code, 1)
        self.assertIn("no prompt that nate typed", text)

    def test_the_text_before_the_yes_must_show_each_name(self) -> None:
        self.show("Item 3 adds CableSettled.", SHOWN)
        self.typed("yes", SHOWN + timedelta(minutes=1))
        self.show(f"Item 4 adds {METHOD}.", SHOWN + timedelta(minutes=2))
        self.typed("yes", SHOWN + timedelta(minutes=3))
        code, text = self.run_record(METHOD, at=SHOWN.isoformat())
        self.assertEqual(code, 1)
        self.assertIn(f"does not show {METHOD}", text)
        self.assertEqual(self.run_record(METHOD, at=(SHOWN + timedelta(minutes=2)).isoformat())[0], 0)

    def test_a_changed_prompt_approves_nothing_at_check_time(self) -> None:
        self.show(f"Item 3 adds {NAME}.", SHOWN)
        self.typed("yes", SHOWN + timedelta(minutes=1))
        self.assertEqual(self.run_record(NAME)[0], 0)
        self.rows[-1]["message"] = {"role": "user", "content": "yes please"}
        self.save()
        self.assertEqual(public_yes.approved_names({NAME}), set())

    def test_a_record_written_by_hand_approves_nothing(self) -> None:
        self.show("Item 3 adds nothing public.", SHOWN)
        self.typed("yes", SHOWN + timedelta(minutes=1))
        folder = self.root / "review" / public_yes.FOLDER
        folder.mkdir(parents=True)
        _ = (folder / "claim.json").write_text(json.dumps({
            "session": SESSION, "time": (SHOWN + timedelta(minutes=1)).isoformat(), "words": "yes", "names": [NAME]}))
        self.assertEqual(public_yes.approved_names({NAME}), set())

    def pages(self) -> None:
        """Set up the List and the saved records of the Review, List and Mockups pages."""
        config = self.root / "config"
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={KEEPER.id}\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"), "USER_ZONE": "UTC"})))
        _ = self.enterContext(patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((KEEPER, ASKER))))

    def item(self, title: str) -> list_records.ListItem:
        return the_list.add(KEEPER.id, title, owner=KEEPER.id, source="nate", changes={})

    def picture(self, item: list_records.ListItem, question: str, identity: str = PICTURE) -> None:
        folder = image_store.images_root(self.root / "review") / identity
        folder.mkdir(parents=True)
        record: image_store.ImageRecord = {
            "id": identity, "owner": KEEPER.id, "registered_at": SHOWN.isoformat(), "title": "The cable names",
            "subject": "", "look_for": [], "file": "fixture.png", "list_item": item.id, "list_keeper": KEEPER.id,
            "questions": [question_record.stored(question_record.Question("Q1", SHOWN.isoformat(), question))]}
        image_store.write_record(folder, record)

    def answer_picture(self, item: list_records.ListItem, identity: str, key: str) -> None:
        """Save nate's approved answer for one picture, as the Mockups page does."""
        attempt: image_store.ImageAnswer = {"message": "approved", "answered": [], "recipients": [], "confirmed": []}
        image_store.write_answers(image_store.images_root(self.root / "review"), {
            "id": identity, "owner": KEEPER.id, "registered_at": SHOWN.isoformat(), "attempts": {f"{key}/1": attempt}})
        with patch.object(the_list, "now", return_value=SHOWN + timedelta(minutes=1)):
            _ = the_list.save_image_answer(KEEPER.id, item.id, key, f"Image {identity}: approved",
                                           image_id=identity, approved=True)

    def staff_question(self, item: list_records.ListItem, question: str, answer: str) -> Path:
        """File a staff question on the item, with nate's answer only in the question record, as List 2615."""
        path = record_store.default_question_folder(ASKER.id) / f"question-{ASKER.id}-fixture.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        log = encode((ReviewLog(SHOWN + timedelta(minutes=1), "nate", f"answer: {answer}"),))
        registration = {"since": "2026-12-16T08:00", "text": "Approve the cable names", "question": question,
                        "asked_by": ASKER.id, "review_id": "Q1", "review_log": log}
        _ = path.write_text("\n".join((
            "---", "record_type: question", "tags: [question]", "status: closed", f"production_id: {ASKER.id}",
            f"asked_by: {ASKER.id}", 'closed_by: "nate"', "registration: " + json.dumps(registration), "---", "",
            "# Approve the cable names", "")), encoding="utf-8")
        exchange = list_exchange.FiledExchange(list_exchange.Source.STAFF_QUESTION, f"question/{ASKER.id}/{path.name}",
            "initial", list_exchange.Direction.QUESTION_TO_NATE, question, SHOWN, ASKER.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.CLOSED)
        store = list_records.item_store(KEEPER.id)
        with store.locked():
            fields, body = store.read(item.id)
            fields["filed_exchanges"] = list_exchange.encode((exchange,))
            store.write(item.id, fields, body)
        return path

    def test_a_list_2615_shape_yes_in_a_filed_staff_question_approves_the_names(self) -> None:
        self.pages()
        item = self.item("Approve the cable names")
        path = self.staff_question(item, f"May Hana add {NAME}?", "yes")
        self.assertEqual(list(list_records.load(KEEPER.id, item.id).log)[-1].source, "nate")
        code, text = self.run_record(NAME, source=item.id)
        self.assertEqual(code, 0, text)
        saved, = (self.root / "review" / public_yes.FOLDER).glob("*.json")
        self.assertEqual(json.loads(saved.read_text())["source"], str(path.resolve()))
        self.assertEqual(public_yes.approved_names({NAME}), {NAME})
        self.assertEqual(self.run_record(METHOD, source=item.id)[0], 1)

    def test_a_mockups_page_answer_approves_by_list_item_or_picture_id(self) -> None:
        self.pages()
        item = self.item("Approve the cable names")
        self.picture(item, f"Do you approve {NAME}?")
        self.answer_picture(item, PICTURE, "review:fixture")
        for source in (item.id, PICTURE):
            with self.subTest(source=source):
                code, text = self.run_record(NAME, source=source)
                self.assertEqual(code, 0, text)
        self.assertEqual(public_yes.approved_names({NAME}), {NAME})

    def test_a_yes_on_one_picture_does_not_approve_a_name_only_in_another_picture_question(self) -> None:
        self.pages()
        item = self.item("Approve the cable names")
        self.picture(item, "Do you approve the colors?")
        self.picture(item, f"Do you approve {NAME}?", OTHER_PICTURE)
        self.answer_picture(item, PICTURE, "review:colors")
        code, text = self.run_record(NAME, source=item.id)
        self.assertEqual(code, 1, text)
        self.assertIn(f"does not show {NAME}", text)
        self.assertEqual(public_yes.approved_names({NAME}), set())

    def test_a_list_page_tell_approves_and_a_part_yes_refuses(self) -> None:
        self.pages()
        item = self.item(f"Add {NAME}")
        for request, words, code in (("part-yes", "yes, but rename it", 1), ("clear-yes", "approved", 0)):
            with self.subTest(words=words):
                _ = the_list.save_feedback(KEEPER.id, item.id, list_records.PageFeedback(request, words))
                the_list.deliver_feedback(KEEPER.id, item.id, request, lambda _item, sent: replace(sent, state="sent"))
                self.assertEqual(self.run_record(NAME, source=item.id)[0], code)
        path = list_records.folder(KEEPER.id) / f"{item.id}.md"
        self.assertEqual(self.run_record(NAME, source=str(path))[0], 0)
        self.assertEqual(public_yes.approved_names({NAME}), {NAME})

    def test_a_name_written_into_the_item_after_nate_types_a_tell_is_not_approved_by_it(self) -> None:
        self.pages()
        item = self.item("Approve the cable work")
        _ = the_list.save_feedback(KEEPER.id, item.id, list_records.PageFeedback("clear-yes", "approved"))
        _ = the_list.update(KEEPER.id, item.id, {"next_step": f"Add {NAME}."}, source="test")
        the_list.deliver_feedback(KEEPER.id, item.id, "clear-yes", lambda _item, sent: replace(sent, state="sent"))
        code, text = self.run_record(NAME, source=item.id)
        self.assertEqual(code, 1, text)
        self.assertIn(f"does not show {NAME}", text)
        self.assertEqual(public_yes.approved_names({NAME}), set())

    def test_a_record_path_to_a_staff_question_outside_the_state_folders_refuses(self) -> None:
        self.pages()
        path = self.root / "elsewhere" / f"question-{ASKER.id}-fixture.md"
        path.parent.mkdir()
        _ = path.write_text("---\nrecord_type: question\n---\n", encoding="utf-8")
        code, text = self.run_record(NAME, source=str(path))
        self.assertEqual(code, 1, text)
        self.assertIn("outside the state folders", text)

    def test_a_saved_record_pointer_is_verified_again_at_check_time(self) -> None:
        self.pages()
        item = self.item("Approve the cable names")
        path = self.staff_question(item, f"May Hana add {NAME}?", "yes")
        self.assertEqual(self.run_record(NAME, source=item.id)[0], 0)
        _ = path.write_text(path.read_text().replace("answer: yes", "answer: no"), encoding="utf-8")
        self.assertEqual(public_yes.approved_names({NAME}), set())
