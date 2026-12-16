"""Test the typed yes record for new public Hana names (List 2968)."""
from __future__ import annotations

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
from scripts.review_links import public_item_approvals, public_yes

SESSION = "0f1e2d3c-4b5a-4968-8776-655443322110"
NAME = "hana_conduit struct CableSettled"
METHOD = "hana_conduit method CableSettled::settle"
SHOWN = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)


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

    def run_record(self, *names: str, at: str = "") -> tuple[int, str]:
        arguments = ["record", "--names-file", str(self.names_file(*names)), *(("--at", at) if at else ())]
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
