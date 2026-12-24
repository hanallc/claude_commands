"""Registration behavior against a private seeded fixture."""

from __future__ import annotations

from scripts.production.question_test_support import legacy_question_store
from scripts.production import list_records
from scripts.agents import remote

import hashlib
import json
import os
import subprocess
import threading
import unittest
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from errno import EAGAIN
from pathlib import Path
from typing import ClassVar, cast, override
from unittest import mock

from scripts.lib import file_lock
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import proposal_issue, proposals_folder, record_store, refused_actions, staff, the_list
from scripts.message import send
from scripts.notify import push_reference, question_pushes, silence
from scripts.review_links import answer_sources, change_browser, for_you, for_you_page, new_item_dialog, reply_proofs, reply_tokens
from scripts.production.issues import Issue, frontmatter
from scripts.production.production_doc import read_production
from scripts.production.cli_fixture import invoke_cli
from scripts.production.staff_test_support import fixture_member
from scripts.production.update_registration_test_support import RegistrationFixture, QuestionRegistration, registration, review

from scripts.production.update_registration_test_support import setUpModule as setUpModule


class RegistrationTests(RegistrationFixture):
    seed_admission: ClassVar[bool] = False

    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.root / "title-config"
        config.mkdir()
        _ = (config / "production.conf").write_text("# whole: 20..\nquestion_title_max_chars=100\n")
        _ = write_config_fixture(config / "notify.conf")
        _ = write_config_fixture(config / "models.conf")
        self.env["CONF_DIR"] = str(config)
        self.env["REVIEW_LINKS_ROOT"] = str(self.root / "review-links")
        self.env["XDG_STATE_HOME"] = str(self.root / "key-state")
        _ = self.enterContext(mock.patch.object(reply_tokens, "platform", "linux"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(config), "REVIEW_LINKS_ROOT": self.env["REVIEW_LINKS_ROOT"],
            "XDG_STATE_HOME": self.env["XDG_STATE_HOME"]})))

    def test_retry_waits_for_an_unreadable_legacy_refusal(self) -> None:
        self.assert_retry_waits_for_legacy_refusal("fixture-refusal", "aabbccddeeff4455aa11223344556677")

    def test_retry_waits_for_an_unreadable_legacy_refusal_hash(self) -> None:
        identity = "fixture-refusal-2"
        digest = hashlib.sha256(identity.encode()).hexdigest()
        self.assertEqual(digest[12], "8")
        self.assert_retry_waits_for_legacy_refusal(identity, digest)

    def assert_retry_waits_for_legacy_refusal(self, identity: str, suffix: str) -> None:
        members = staff.snapshot()
        asker = members.by_id(self.owner_id)
        assert asker is not None
        draft = registration.RefusalQuestion(identity, "Archive the draft", "mv draft archive",
                                             "The command needs approval.", "Keep the draft.", (),
                                             "Where should the draft go?")
        moment = datetime(2026, 12, 5, tzinfo=timezone.utc)
        folder = record_store.default_question_folder(self.owner_id)
        folder.mkdir(parents=True, exist_ok=True)
        legacy = folder / f"question-{asker.id}-refusal-{suffix}.md"
        item = registration.OutstandingItem(since="2026-12-05T00:00", text=draft.action, question=draft.why,
                                            asked_by=asker.id, permission_refusals=[draft.identity])
        registration.write_question_record(registration.QuestionRecord(legacy, asker.id, asker.id, item, "open"))
        read_question = registration.read_question_record

        def read(path: Path, owner: staff.StaffId) -> registration.QuestionRecord:
            if path == legacy:
                raise PermissionError("The legacy question is temporarily unreadable.")
            return read_question(path, owner)

        with (staff.supplied_snapshot(members),
              mock.patch.object(the_list, "refusal_needs_filing", return_value=True),
              mock.patch.object(answer_sources, "file_saved_question") as file,
              mock.patch.object(registration, "read_question_record", side_effect=read)):
            failure = ""
            try:
                _ = registration.file_refusal_question(asker, moment, draft)
            except OSError as error:
                failure = str(error)
            self.assertEqual(list(folder.glob("question-*.md")), [legacy])
            self.assertIn("An older question could not be read", failure)
            file.assert_not_called()

        with (staff.supplied_snapshot(members),
              mock.patch.object(the_list, "refusal_needs_filing", return_value=True),
              mock.patch.object(answer_sources, "file_saved_question") as file):
            saved = registration.file_refusal_question(asker, moment, draft)
            self.assertEqual(saved.path, legacy)
            self.assertEqual(list(folder.glob("question-*.md")), [legacy])
            file.assert_called_once_with(saved, members, required=True)

    def test_studio_filing_distinguishes_the_list_write_lock(self) -> None:
        busy = BlockingIOError(EAGAIN, "The lock is busy.")
        store = record_store.NumberedRecords(self.owner_id, "list", "L", "List item", list_records.ListError)
        with mock.patch.object(record_store, "exclusive", side_effect=busy), self.assertRaises(OSError) as held:
            with store.locked():
                self.fail("The List lock must fail before the write.")
        self.assertEqual(registration.studio_filing_reason(held.exception), "Another process has locked the List file.")
        for name in ("question.lock", "question-numbers.lock"):
            with self.subTest(lock=name):
                with self.assertRaises(OSError) as wrapped, store.locked():
                    cause = BlockingIOError(EAGAIN, "The lock is busy.", str(self.root / name))
                    raise OSError("Studio filing failed.") from cause
                self.assertEqual(registration.studio_filing_reason(wrapped.exception), "Another process holds a lock.")

    def test_question_link_shows_the_studio_filing_error(self) -> None:
        error = BlockingIOError(EAGAIN, "The number lock is busy.", str(self.root / "question-numbers.lock"))
        row = for_you.ForYouRow("question/fixture", "action", "Archive the draft", "", "", "", "", "", "", "",
                              "open", "automatic", studio_filing_error=registration.studio_filing_reason(error))
        record = registration.QuestionRecord(self.root / "question.md", self.owner_id, self.owner_id,
            registration.OutstandingItem(since="2026-12-05T00:00", text=row.title, asked_by=self.owner_id,
                                         question="Where should the draft go?", permission_refusals=["fixture"],
                                         studio_filing_error="The List file is locked by another writer."), "open")
        registration.write_question_record(record)
        stored = registration.read_question_record(record.path, record.owner).item.get("studio_filing_error", "")
        with (mock.patch.object(refused_actions, "retry_minutes", return_value=1),
              mock.patch.object(refused_actions, "filing_failure_limit", return_value=3)):
            expected = ('<p role="status">Studio could not add this question. ' +
                        'Another process holds a lock. It is tried again each minute.</p>')
            self.assertEqual(for_you_page.question_link(row), expected)
            saved = replace(row, studio_filing_error=registration.StudioFilingReason(stored))
            self.assertEqual(for_you_page.question_link(saved), expected)

    def test_a_filed_refusal_clears_its_fault_after_a_busy_question_lock(self) -> None:
        members = staff.snapshot()
        folder = record_store.default_question_folder(self.owner_id)
        folder.mkdir(parents=True, exist_ok=True)
        record = registration.QuestionRecord(
            folder / f"question-{self.owner_id}-refusal-fixture.md", self.owner_id, self.owner_id,
            registration.OutstandingItem(since="2026-12-05T00:00", text="Archive the draft", asked_by=self.owner_id,
                                         question="Where should the draft go?", permission_refusals=["fixture"],
                                         studio_filing_error="The List file could not be read."), "open")
        registration.write_question_record(record)
        lock = registration.outstanding_path_for_owner(self.owner_id).with_suffix(".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        held, release = threading.Event(), threading.Event()

        def hold() -> None:
            with file_lock.exclusive(lock):
                held.set()
                _ = release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        self.addCleanup(holder.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(10))
        timer = threading.Timer(0.2, release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with staff.supplied_snapshot(members), mock.patch.object(the_list, "refusal_needs_filing", return_value=False):
            registration.file_open_refusal_in_studio(record, members)
        self.assertNotIn("studio_filing_error", record.item)
        stored = registration.read_question_record(record.path, record.owner)
        self.assertNotIn("studio_filing_error", stored.item)

    def isolate_pushes(self) -> None:
        _ = write_config_fixture(Path(self.env["CONF_DIR"]) / "send.conf")
        self.env["NOTIFY_STATE_DIR"] = str(self.root / "notify")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"NOTIFY_STATE_DIR": self.env["NOTIFY_STATE_DIR"]})))
        _ = self.enterContext(mock.patch.object(send, "STATE", self.root / "message"))

    def bind_push(self, record: registration.QuestionRecord) -> question_pushes.Binding:
        reference = push_reference.admission_reference("decision.choices", str(record.path))
        assert reference["kind"] == "question"
        with silence.locked():
            return question_pushes.bind_locked(push_reference.PushIdentity("Override sender", "custom key", reference), emergency=True)

    @legacy_question_store()
    def test_question_push_retirement_follows_terminal_writes(self) -> None:
        self.isolate_pushes()
        identities = registration.QuestionStaff.read()
        scope = registration.question_scope(self.owner_id, identities.record)
        for route in ("answer", "feedback", "cli", "accepted reply", "unbound"):
            with self.subTest(route=route), mock.patch.object(send, "cancel_user_push", return_value=(0, "cancelled")) as cancel:
                title = "Choose the layout " + route
                if route == "accepted reply":
                    token = reply_tokens.RawReplyToken("r" + "b" * 42)
                    request = f"r1-{'b' * 32}-question-{self.owner_id}"
                    details = new_item_dialog.ReviewSubmission(
                        request, "a" * 64, new_item_dialog.NoEvidence(), (),
                        reply_proof=reply_tokens.LegacyReplyProof(reply_tokens.digest(token)))
                    parts = registration.QuestionParts(ask=title, context="", items=[], recommend="", choices=[])
                    record = registration.ask(scope, title, parts, "", registration.Ranking(), identities=identities,
                        outgoing=registration.QuestionFromReview(title, "The owner answers.", details, lambda _id, _path: None))
                else:
                    _ = self.run_ask(title, "Which layout should we use?")
                    record = registration.read_question_record(self.question_record_path(title), self.owner_id)
                binding = None if route == "unbound" else self.bind_push(record)
                if route == "accepted reply":
                    registration.record_followup_reply(record.item, "Use the desktop layout.", record.owner)
                    registration.write_question_record(record)
                    cancel.assert_not_called()
                    done = self.run_command("answer", "--key", registration.open_item_key(record))
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                elif route == "cli":
                    for _attempt in range(2):
                        done = self.run_command("answer", "--item", title)
                        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                else:
                    selected = change_browser.WaitingQuestion(change_browser.question_key(record), "example", record,
                                                               self.doc, record.owner, record.asker)
                    change_browser.save_question_record(scope, selected, "feedback" if route == "feedback" else "answer",
                        "Use the desktop layout.", change_browser.SelectedQuestionSave(), before_write=lambda: None)
                self.assertEqual(push_reference.read_question(record.path).status, "closed")
                question_pushes.answer_saved(record.path)
                if binding is None:
                    cancel.assert_not_called()
                else:
                    cancel.assert_called_once_with(binding.identity)
                    self.assertFalse(question_pushes.binding_path(binding.identity.sender, binding.identity.key).exists())

    @legacy_question_store()
    def test_failed_question_push_retirement_keeps_the_saved_answer_and_retries(self) -> None:
        self.isolate_pushes()
        title = "Choose the layout"
        _ = self.run_ask(title, "Which layout should we use?")
        path = self.question_record_path(title)
        record = registration.read_question_record(path, self.owner_id)
        binding = self.bind_push(record)
        with mock.patch.object(send, "cancel_user_push", side_effect=[(3, "fixture cancellation failed"), (0, "cancelled")]) as cancel:
            with (mock.patch.object(registration, "write_text_atomic", side_effect=OSError("write refused")),
                  self.assertRaises(OSError)):
                registration.write_question_record(replace(record, status="closed"))
            cancel.assert_not_called()
            self.assertEqual(push_reference.read_question(path).status, "open")
            done = self.run_command("answer", "--item", title)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(push_reference.read_question(path).status, "closed")
            self.assertIsNotNone(question_pushes.read_binding(question_pushes.binding_path(binding.identity.sender, binding.identity.key)))
            self.assertIn("Answer saved. Push retirement pending", (self.state / "notifier/notifier.log").read_text())
            self.assertEqual(question_pushes.drain(), 0)
            self.assertEqual(question_pushes.drain(), 0)
        self.assertEqual(cancel.call_count, 2)

    @legacy_question_store()
    def test_question_push_survives_rollback_after_the_notifier_reads(self) -> None:
        self.isolate_pushes()
        title = "Choose the layout"
        _ = self.run_ask(title, "Which layout should we use?")
        path = self.question_record_path(title)
        record = registration.read_question_record(path, self.owner_id)
        binding = self.bind_push(record)
        binding_file = question_pushes.binding_path(binding.identity.sender, binding.identity.key)
        identities = registration.QuestionStaff.read()
        scope = registration.question_scope(self.owner_id, identities.record)

        def refuse_list_write() -> None:
            self.assertIn("\nstatus: closed\n", path.read_text())
            self.assertEqual(question_pushes.drain(), 0)
            raise OSError("list write refused")

        with mock.patch.object(send, "cancel_user_push", return_value=(0, "cancelled")) as cancel:
            with self.assertRaisesRegex(OSError, "list write refused"):
                registration.store_questions(scope, [], identities, write_list=refuse_list_write)
            self.assertEqual(push_reference.read_question(path).status, "open")
            self.assertEqual(question_pushes.read_binding(binding_file), binding)
            cancel.assert_not_called()
            registration.store_questions(scope, [], identities)
            cancel.assert_called_once_with(binding.identity)
            self.assertEqual(push_reference.read_question(path).status, "closed")
            self.assertFalse(binding_file.exists())

    @legacy_question_store()
    def test_f079_new_question_keeps_the_answer_at_a_late_collision(self) -> None:
        identities = registration.QuestionStaff.read()
        scope = registration.question_scope(self.owner_id, identities.record)
        token = reply_tokens.RawReplyToken("r" + "b" * 42)
        proof = reply_tokens.LegacyReplyProof(reply_tokens.digest(token))

        def file(title: str, before_write: Callable[[str, Path], None]) -> registration.QuestionRecord:
            nonce = hashlib.sha256(title.encode()).hexdigest()[:32]
            request = f"r1-{nonce}-question-{self.owner_id}"
            details = new_item_dialog.ReviewSubmission(request, "a" * 64, new_item_dialog.NoEvidence(), (),
                                                       reply_proof=proof)
            parts = registration.QuestionParts(ask=title, context="", items=[], recommend="", choices=[])
            return registration.ask(
                scope, title, parts, "", registration.Ranking(), identities=identities,
                outgoing=registration.QuestionFromReview(title, "The owner answers.", details, before_write))

        answered = file("First question", lambda _identity, _path: None)
        answered.item["followups"] = [{"followup": "First question", "reply": "The peer answered."}]
        registration.write_question_record(answered)
        original = answered.path.read_bytes()
        occupied: list[Path] = []

        def sync_answer(_identity: str, path: Path) -> None:
            if not occupied:
                occupied.append(path)
                _ = answered.path.rename(path)

        saved = file("Second question", sync_answer)
        collision, = occupied
        self.assertTrue(collision.read_bytes() == original)
        self.assertEqual(saved.path, collision.with_stem(collision.stem + "-2"))
        self.assertEqual(saved.item.get("review_id"), "Q2")
        note = saved.path.read_text(encoding="utf-8")
        self.assertFalse(token in note)
        self.assertFalse(proof.sha256 in note)
        self.assertFalse(any(field in note for field in reply_proofs.SUBMISSION_FIELDS))
        details = new_item_dialog.read_submission(saved.item.get("review_submission"))
        identity = reply_proofs.SubmissionIdentity("Q2", details.request_id)
        self.assertTrue(reply_proofs.read(identity).reply == proof)

    @legacy_question_store()
    def test_f072_question_numbering_scans_the_former_folder(self) -> None:
        identities = registration.QuestionStaff.read()
        scope = registration.question_scope(self.owner_id, identities.record)

        def file(title: str, request_id: str) -> registration.QuestionRecord:
            details = new_item_dialog.ReviewSubmission(request_id, "a" * 64, new_item_dialog.NoEvidence(), ())
            parts = registration.QuestionParts(ask=title, context="", items=[], recommend="", choices=[])
            _ = registration.ask(scope, title, parts, "", registration.Ranking(), identities=identities,
                                 outgoing=registration.QuestionFromReview(title, "The owner answers.", details, lambda _id, _path: None))
            record = registration.question_records(scope, identities)
            return next(item for item in record if item.item["text"] == title)

        first = file("First question", "first-request")
        synced = replace(first, path=first.path.with_name("question-synced.md"),
                         item={**first.item, "text": "Synced question", "review_id": "Q2"})
        _ = synced.path.write_text(first.path.read_text().replace('"Q1"', '"Q2"').replace("First question", "Synced question"))
        current = self.root / "new-questions"
        document = self.doc.read_text().replace(str(self.root / "issues"), str(current))
        _ = self.doc.write_text(document)
        second = file("Next question", "next-request")
        self.assertEqual((second.path.parent, second.item.get("review_id")), (current, "Q3"))
        self.assertIn('"Q2"', synced.path.read_text())

    def test_ask_checks_both_titles_before_review_and_reads_the_current_limit(self) -> None:
        config = Path(self.env["CONF_DIR"]) / "production.conf"
        for limit in (40, 48):
            _ = config.write_text(f"# whole: 20..\nquestion_title_max_chars={limit}\n")
            for option in ("--text", "--ask"):
                with self.subTest(limit=limit, option=option), mock.patch.object(review, "review_question") as reviewer:
                    titles = {"--text": "Choose the layout", "--ask": "Keep the layout?"}
                    titles[option] = "x" * (limit + 1)
                    result = self.run_command("ask", "--text", titles["--text"], "--ask", titles["--ask"])
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    for words in (option, str(limit), str(limit + 1), "--context", "--item"):
                        self.assertIn(words, result.stdout)
                    reviewer.assert_not_called()
                    self.assertEqual(self.open_rows(), [])
            title = "t" * limit
            with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted(title)):
                result = self.run_command("ask", "--text", title, "--ask", title)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(title, [row["text"] for row in self.open_rows()])
            result = self.run_command("answer", "--item", title)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_replacement_refuses_new_and_changed_invalid_titles_before_review(self) -> None:
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep the layout?")):
            _ = self.run_ask("Choose the layout", "Keep the layout?")
        before = self.question_record_path("Choose the layout").read_bytes()
        for title in ("x" * 101, "Choose the layout\nFull context", "Choose the layout\rFull context"):
            for entry in (title, {"text": title, "question": "Keep the layout?"}):
                with self.subTest(entry=entry), mock.patch.object(review, "review_question") as reviewer:
                    state = self.question_state([entry])
                    result = self.run_command("questions", "--state", str(state))
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("--context and --item", result.stdout)
                    reviewer.assert_not_called()
                    self.assertEqual(self.question_record_path("Choose the layout").read_bytes(), before)
                    self.assertEqual([row["text"] for row in self.open_rows()], ["Choose the layout"])

    @legacy_question_store()
    def test_replacement_names_legacy_invalid_titles_and_keeps_their_records(self) -> None:
        for title in ("x" * 101, "Choose the layout\nFull context"):
            with self.subTest(title=title):
                with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep the layout?")):
                    _ = self.run_ask("Choose the layout", "Keep the layout?")
                path = self.question_record_path("Choose the layout")
                raw = path.read_text()
                registration_line = next(line for line in raw.splitlines() if line.startswith("registration: "))
                item = cast(registration.OutstandingItem, json.loads(registration_line.removeprefix("registration: ")))
                item["text"] = title
                _ = path.write_text(raw.replace(registration_line, "registration: " + json.dumps(item))
                                    .replace("# Choose the layout\n", "# " + title + "\n"))
                before = path.read_bytes()
                state = self.question_state([{"text": title}])
                with mock.patch.object(review, "review_question") as reviewer:
                    result = self.run_command("questions", "--state", str(state))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("questions: reword", result.stdout)
                self.assertIn(title, result.stdout)
                reviewer.assert_not_called()
                self.assertEqual(path.read_bytes(), before)
                result = self.run_command("answer", "--item", title)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @legacy_question_store()
    def test_record_writer_refuses_changed_title_and_ask_without_changing_the_file(self) -> None:
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep the layout?")):
            _ = self.run_ask("Choose the layout", "Keep the layout?")
        path = self.question_record_path("Choose the layout")
        with mock.patch.dict(os.environ, self.env):
            identities = registration.QuestionStaff.read()
            record = registration.question_records(read_production("example"), identities)[0]
        before = path.read_bytes()
        for field in ("text", "ask"):
            with self.subTest(field=field):
                item = record.item.copy()
                if field == "text":
                    item["text"] = "x" * 101
                else:
                    assert "parts" in item
                    item["parts"] = {**item["parts"], "ask": "x" * 101}
                changed = registration.QuestionRecord(path, record.owner, record.asker, item, "open")
                with self.assertRaisesRegex(registration.RegistrationFailure, "limit is 100"):
                    registration.write_question_record(changed)
                self.assertEqual(path.read_bytes(), before)

    @legacy_question_store()
    def test_record_writer_keeps_a_legacy_title_but_refuses_a_changed_long_ask(self) -> None:
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep the layout?")):
            _ = self.run_ask("Choose the layout", "Keep the layout?")
        path = self.question_record_path("Choose the layout")
        original = path.read_text()
        line = next(line for line in original.splitlines() if line.startswith("registration: "))
        item = cast(registration.OutstandingItem, json.loads(line.removeprefix("registration: ")))
        title = "A legacy title " + "x" * 100
        item["text"] = title
        assert "parts" in item
        item["parts"]["ask"] = title
        _ = path.write_text(original.replace(line, "registration: " + json.dumps(item)))
        with mock.patch.dict(os.environ, self.env):
            identities = registration.QuestionStaff.read()
            record = registration.question_records(read_production("example"), identities)[0]
        before = path.read_bytes(), path.stat().st_mtime_ns
        registration.write_question_record(record)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        record.item["parts"] = {**item["parts"], "ask": title + " changed"}
        with self.assertRaisesRegex(registration.RegistrationFailure, "ask: .*limit is 100"):
            registration.write_question_record(record)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        record.item["parts"] = {**item["parts"], "ask": "Keep the layout?"}
        registration.write_question_record(record)
        saved = cast(registration.OutstandingItem, json.loads(frontmatter(path)["registration"][0]))
        self.assertEqual(saved["text"], title)
        assert "parts" in saved
        self.assertEqual(saved["parts"]["ask"], "Keep the layout?")

    def test_closed_review_questions_keep_answer_words_after_replay_history_expires(self) -> None:
        _ = self.run_ask('Choose the layout','Which layout should we use?')
        path = self.question_record_path('Choose the layout')
        registration.record_review_log(path,'answer: Keep the plain layout.')
        done = self.run_command('answer','--item','Choose the layout')
        self.assertEqual(done.returncode,0,done.stdout+done.stderr)
        self.assertEqual(registration.answered_items(self.outstanding(),datetime.now(timezone.utc)+timedelta(days=3)),[])
        saved = registration.read_question_record(path, self.owner_id)
        self.assertEqual(saved.status, 'closed')
        self.assertIn('Keep the plain layout.', saved.item.get('review_log', ''))

    @legacy_question_store()
    def test_shared_proposals_and_questions_follow_staff_rename_and_transfer_without_rewrites(self) -> None:
        owner_id = self.owner_id
        unit_id = self.fixture_staff_id("alpha")
        destination_doc = self.doc.with_name("other-production.md")
        _ = destination_doc.write_text(self.doc.read_text())
        destination = fixture_member("showrunner", name="destination",
                                     doc=staff.LiveDoc(remote.local_machine(), destination_doc))
        proposal = self.root / "issues/layout-proposal.md"
        _ = proposal.write_text("\n".join([
            "---", "status: open", "tags: [issue, proposal]", "proposal_id: P1",
            f"proposed_by: {unit_id}", f"unit: {unit_id}", "date_created: 2026-11-02",
            "---", "A separate proposal.", "",
        ]))
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep this layout?")):
            for title, asker in (("Choose the layout", str(unit_id)), ("Choose the colors", "")):
                filed = self.run_command("ask", "--text", title, "--ask", "Keep this layout?",
                                         "--unit", asker)
                self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        questions = list((self.root / "issues").glob("question-*.md"))
        self.assertEqual(len(questions), 2)
        self.assertEqual({frontmatter(path)["production_id"][0] for path in questions}, {owner_id})
        self.assertEqual({frontmatter(path)["asked_by"][0] for path in questions}, {owner_id, unit_id})
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in [proposal, *questions]}
        _ = staff.rename(owner_id, "renamed-owner")
        new_unit_name = "renamed"
        _ = staff.rename(unit_id, new_unit_name)
        for transferred in (False, True):
            with self.subTest(transferred=transferred):
                if transferred:
                    _ = staff.move(unit_id, staff.ReportsTo(destination.id))
                self.assertEqual([issue.path for issue in proposals_folder.open_proposals(self.doc)],
                                 [] if transferred else [proposal])
                self.assertEqual([issue.path for issue in proposals_folder.open_proposals(destination_doc)],
                                 [proposal] if transferred else [])
                self.assertEqual(proposal_issue.proposal_unit(Issue(proposal, frontmatter(proposal))), new_unit_name)
                listed = self.run_command("questions-table")
                self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
                for text in ("Choose the layout", "Choose the colors", new_unit_name, "renamed-owner"):
                    self.assertIn(text, listed.stdout)
                self.assertNotIn("A separate proposal", listed.stdout)
                other = invoke_cli(registration, registration.main,
                                   ["questions-table", "--production", destination.name],
                                   self.env, self.checkout, production_state=True)
                self.assertEqual(other.returncode, 0, other.stdout + other.stderr)
                self.assertEqual(other.stdout.strip(), "no open questions")
                self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                                  for path in before}, before)

    def check_question_reopening(self, minutes: int) -> tuple[str, str]:
        title = "Choose the layout"
        first = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
        moment = first

        def now(zone: tzinfo | None = None) -> datetime:
            return moment.astimezone(zone)

        with (mock.patch.object(registration, "datetime", wraps=datetime, now=now),
              mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep this layout?"))):
            _ = self.run_ask(title, "Keep this layout?")
            path = self.question_record_path(title)
            original = self.open_rows()[0]
            answered = self.run_command("answer", "--item", title)
            self.assertEqual(answered.returncode, 0, answered.stdout + answered.stderr)
            self.assertEqual(registration.read_question_record(path, self.owner_id).status, "closed")
            moment = first + timedelta(minutes=minutes)
            _ = self.run_ask(title, "Keep this layout?")
        reopened = self.open_rows()[0]
        self.assertNotEqual(self.question_record_path(title), path)
        self.assertEqual((original["review_id"], reopened["review_id"]), ("Q1", "Q2"))
        self.assertEqual(registration.read_question_record(path, self.owner_id).status, "closed")
        return original["since"], reopened["since"]

    def test_reopening_a_question_in_a_later_minute_changes_since(self) -> None:
        first, reopened = self.check_question_reopening(1)
        self.assertNotEqual(reopened, first)

    def test_same_minute_reopening_gets_a_new_id_with_the_same_timestamp(self) -> None:
        first, reopened = self.check_question_reopening(0)
        self.assertEqual(reopened, first)

    @legacy_question_store()
    def test_question_from_a_linked_checkout_uses_the_showrunner_relative_proposals_folder(self) -> None:
        main = self.checkout
        relative = self.doc.relative_to(main)
        _ = self.doc.write_text("\n".join(
            "- **Proposals:** `questions`" if line.startswith("- **Proposals:**") else line
            for line in self.doc.read_text().splitlines()) + "\n")
        _ = self.git("add", str(relative))
        _ = self.git("commit", "-m", "Use a relative question folder")
        owner = self.root / "question-owner-checkout"
        unit = self.root / "question-unit-checkout"
        _ = self.git("worktree", "add", "-b", "question-owner", str(owner))
        _ = self.git("worktree", "add", "-b", "question", str(unit))
        owner_id = self.fixture_staff_id()
        asker_id = self.fixture_staff_id("alpha")
        _ = staff.set_doc(owner_id, staff.LiveDoc(remote.local_machine(), owner / relative))
        self.capture_fixture_admission()
        self.checkout = unit
        self.doc = unit / relative
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep this layout?")):
            filed = self.run_command("ask", "--text", "Choose the shared layout", "--ask", "Keep this layout?",
                                     "--unit", str(asker_id))
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        records = list((owner / "questions").glob("question-*.md"))
        self.assertEqual(len(records), 1)
        self.assertFalse((unit / "questions").exists())
        self.assertIn(f"asked_by: {asker_id}", records[0].read_text().splitlines())
        self.checkout = owner
        self.doc = owner / relative
        listed = self.run_command("questions-table")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertIn("Choose the shared layout", listed.stdout)
        self.assertIn("waiting for your answer", listed.stdout)

    def ambiguous_question_document(self) -> tuple[Path, staff.StaffId, staff.StaffId]:
        relative = self.doc.relative_to(self.checkout)
        other = self.root / "other-owner-checkout"
        caller = self.root / "ambiguous-caller-checkout"
        _ = self.git("worktree", "add", "-b", "other-question-owner", str(other))
        _ = self.git("worktree", "add", "-b", "ambiguous-question-caller", str(caller))
        second = fixture_member("showrunner", name="other-question-owner",
                                doc=staff.LiveDoc(remote.local_machine(), other / relative))
        return caller / relative, self.fixture_staff_id(), second.id

    def test_ask_uses_the_staff_name_when_checkouts_share_a_document_path(self) -> None:
        document, first, second = self.ambiguous_question_document()
        asker_id = self.fixture_staff_id("alpha")
        staff_file = self.state / "staff/staff.json"
        before = staff_file.read_bytes()
        self.checkout = document.parents[2]
        self.doc = document
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep this layout?")):
            result = self.run_command("ask", "--text", "Choose the layout", "--ask", "Keep this layout?",
                                      "--unit", str(asker_id))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        question, = registration.list_question_paths(first)
        self.assertEqual(registration.read_question_record(question, first).owner, first)
        self.assertFalse(list(registration.list_question_paths(second)))
        self.assertEqual(staff_file.read_bytes(), before)

    def test_footer_sources_reports_ambiguous_document_ownership_without_a_traceback(self) -> None:
        from scripts.production import footer_counts

        document, first, second = self.ambiguous_question_document()
        staff_file = self.state / "staff/staff.json"
        before = staff_file.read_bytes(), staff_file.stat().st_mtime_ns
        def read_sources() -> int:
            for path in footer_counts.sources(document):
                print(path)
            return 0

        result = invoke_cli(footer_counts, read_sources, [], self.env, self.checkout, production_state=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(document), result.stdout.splitlines())
        self.assertIn("unavailable", result.stderr)
        self.assertIn(str(first), result.stderr)
        self.assertIn(str(second), result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual((staff_file.read_bytes(), staff_file.stat().st_mtime_ns), before)

    def test_unit_files_and_lists_questions_from_linked_and_main_checkouts(self) -> None:
        main = self.checkout
        relative = self.doc.relative_to(main)
        owner_id = self.fixture_staff_id()
        asker_id = self.fixture_staff_id("alpha")
        owner = self.root / "owner-checkout"
        unit = self.root / "unit-checkout"
        _ = self.git("worktree", "add", "-b", "owner-copy", str(owner))
        _ = self.git("worktree", "add", "-b", "unit-copy", str(unit))
        _ = staff.set_doc(owner_id, staff.LiveDoc(remote.local_machine(), owner / relative))
        self.capture_fixture_admission()
        asker = staff.by_id(asker_id)
        assert asker is not None
        _ = staff.set_worktree(asker_id, staff.PresentWorktree(remote.local_machine(), unit), expected=asker.worktree)
        staff_file = self.state / "staff/staff.json"
        before = staff_file.read_bytes()
        cases = ((unit, "Unit checkout question", True),
                 (main, "Main checkout question", True),
                 (unit, "Parent document question", False))
        for checkout, title, select_production in cases:
            with self.subTest(checkout=checkout, select_production=select_production):
                self.checkout: Path = checkout
                self.doc: Path = relative
                with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep this layout?")):
                    arguments = ["ask", "--text", title, "--ask", "Keep this layout?", "--unit", str(asker_id)]
                    if select_production:
                        filed = self.run_command(*arguments)
                    else:
                        filed = invoke_cli(registration, registration.main, arguments,
                                           self.env, self.checkout, production_state=True)
                self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
                listed = self.run_command("questions-table")
                self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
                self.assertIn(title, listed.stdout)
        records = list(registration.list_question_paths(owner_id))
        self.assertEqual(len(records), len(cases))
        for path in records:
            record = registration.read_question_record(path, owner_id)
            self.assertEqual((record.asker, record.owner), (asker_id, owner_id))
        self.assertEqual(staff_file.read_bytes(), before)

    def test_ask_with_parts_stores_them_beside_the_joined_text_and_a_later_list_keeps_them(self) -> None:
        arguments = ("ask", "--ask", "Approve both page changes to land?", "--context", "Two changes wait on your look.",
                     "--item", "AWS region filter\nAfter: http://127.0.0.1:8765/console/?page=images",
                     "--item", "Memory bar", "--recommend", "go for both; the checks pass",
                     "--choice", "go for both", "--choice", "no")
        joined = ("Approve both page changes to land?\n\nTwo changes wait on your look.\n\n"
                  + "1. AWS region filter\nAfter: http://127.0.0.1:8765/console/?page=images\n2. Memory bar\n\n"
                  + "Recommended: go for both; the checks pass\n\nChoices:\n- go for both\n- no")
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("reviewed text")) as reviewer:
            filed = self.run_command(*arguments)
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        self.assertEqual(reviewer.call_args.args[1], joined)
        row, = cast(list[dict[str, object]], cast(object, self.open_rows()))
        self.assertEqual((row["text"], row["question"]), ("Approve both page changes to land?", joined))
        self.assertEqual(row["parts"], {
            "ask": "Approve both page changes to land?", "context": "Two changes wait on your look.",
            "items": ["AWS region filter\nAfter: http://127.0.0.1:8765/console/?page=images", "Memory bar"],
            "recommend": "go for both; the checks pass", "choices": ["go for both", "no"]})
        state = self.question_state([{"text": "Approve both page changes to land?"}])
        listed = self.run_command("questions", "--state", str(state))
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertEqual(cast(list[dict[str, object]], cast(object, self.open_rows()))[0]["parts"], row["parts"])
        for refused, reason in (
                (("--choice", "yes", "--recommend", "yes"), "at least two --choice and one --recommend"),
                (("--choice", "yes", "--choice", "no"), "at least two --choice and one --recommend")):
            with self.subTest(refused=refused):
                result = self.run_command("ask", "--text", "Other", "--ask", "Keep it?", *refused)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(reason, result.stdout)
        old_form = self.run_command("ask", "--text", "Other", "--question", "Keep it?")
        self.assertEqual(old_form.returncode, 2, old_form.stdout + old_form.stderr)
        self.assertIn("--ask", old_form.stderr)
        self.assertEqual(len(self.open_rows()), 1)

    @legacy_question_store()
    def test_question_without_a_proposals_line_can_be_filed_listed_and_answered(self) -> None:
        _ = self.doc.write_text("\n".join(line for line in self.doc.read_text().splitlines()
                                         if not line.startswith("- **Proposals:**")) + "\n")
        owner = self.fixture_staff_id()
        folder = self.state / "showrunner" / owner / "questions"
        state = self.question_state([{"text": "Choose the layout", "question": "Keep this layout?"}])
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Keep this layout?")):
            filed = self.run_command("questions", "--state", str(state))
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        records = list(folder.glob("question-*.md"))
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertIn(f"asked_by: {owner}", record.read_text().splitlines())
        self.assertEqual(self.open_rows()[0]["asked_by"], owner)
        self.assertFalse(self.outstanding().exists())
        self.assertEqual(list((self.root / "issues").iterdir()), [])

        listed = self.run_command("questions-table")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertIn("Choose the layout", listed.stdout)
        self.assertIn("waiting for your answer", listed.stdout)
        answered = self.run_command("answer", "--item", "Choose the layout")
        self.assertEqual(answered.returncode, 0, answered.stdout + answered.stderr)
        self.assertIn("answer: ok", answered.stdout)
        self.assertIn("status: closed", record.read_text().splitlines())
        self.assertEqual(self.open_rows(), [])
        listed_after_answer = self.run_command("questions-table")
        self.assertEqual(listed_after_answer.returncode, 0, listed_after_answer.stdout + listed_after_answer.stderr)
        self.assertEqual(listed_after_answer.stdout.strip(), "no open questions")

    def test_producer_closes_its_own_questions_without_a_production(self) -> None:
        producer = fixture_member("producer", name="dwight")
        environment = {**self.env, "CLAUDE_CODE_SESSION_ID": producer.current_session, "CODEX_THREAD_ID": ""}
        showrunner = staff.snapshot().by_id(self.owner_id)
        assert showrunner is not None
        showrunner_environment = {**environment, "CLAUDE_CODE_SESSION_ID": showrunner.current_session}

        def run(*arguments: str, env: dict[str, str] = environment) -> subprocess.CompletedProcess[str]:
            return invoke_cli(registration, registration.main, list(arguments), env, self.checkout, production_state=True)

        for action, title in (("answer", "Choose the layout"), ("withdraw", "Choose the colors")):
            with self.subTest(action=action):
                question = title + "?"
                with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted(question)):
                    filed = run("ask", "--ask", question, "--text", title)
                self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
                listed = run("questions-table")
                self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
                self.assertIn(title, listed.stdout)

                refused = run(action, "--item", title, env=showrunner_environment)
                self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
                self.assertIn("the following arguments are required: --production", refused.stderr)

                closed = run(action, "--item", title)
                self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
                self.assertIn(f"{action}: ok — dwight: {title}", closed.stdout)
                listed_after_close = run("questions-table")
                self.assertEqual(listed_after_close.returncode, 0, listed_after_close.stdout + listed_after_close.stderr)
                self.assertNotIn(title, listed_after_close.stdout)
                records = registration.question_records_for_document(producer, registration.QuestionStaff.read())
                record, = (record for record in records if record.item["text"] == title)
                self.assertTrue(registration.list_question_path(record.path))
                self.assertEqual(record.status, "closed")

    def test_ask_refuses_to_replace_an_open_legacy_question_from_the_same_asker(self) -> None:
        title = "Choose the layout"
        legacy = self.outstanding()
        original = {"since": "2026-10-06T08:00", "text": title,
                    "question": "Keep this layout?", "asked_by": "alpha"}
        _ = legacy.write_text(json.dumps([original]) + "\n")

        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Use the new layout?")):
            result = self.run_command("ask", "--text", title, "--ask", "Use the new layout?", "--unit", "alpha")

        self.assertEqual(json.loads(legacy.read_text()), [original])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(f"{title}: a legacy question from this asker is already open", result.stdout)

    def test_question_migration_without_a_proposals_line_preserves_records_on_a_rerun(self) -> None:
        _ = self.doc.write_text("\n".join(line for line in self.doc.read_text().splitlines()
                                         if not line.startswith("- **Proposals:**")) + "\n")
        owner = self.fixture_staff_id()
        folder = self.state / "showrunner" / owner / "questions"
        question = {"since": "2026-10-06T08:00", "text": "Choose the layout",
                    "question": "Keep this layout?", "asked_by": str(owner)}
        reminder = {"since": "2026-10-06T09:00", "text": "Review the colors"}
        legacy = self.outstanding()
        _ = legacy.write_text(json.dumps([question, reminder]) + "\n")
        migrated = self.run_command("migrate-questions")
        self.assertEqual(migrated.returncode, 0, migrated.stdout + migrated.stderr)
        records = list(folder.glob("question-*.md"))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(legacy.read_text()), [reminder])
        self.assertEqual(next(row for row in self.open_rows() if "question" in row), question | {"review_id": "Q1"})
        self.assertEqual(list((self.root / "issues").iterdir()), [])
        paths = [legacy, *records]
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
        repeated = self.run_command("migrate-questions")
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(list(folder.glob("question-*.md")), records)
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}, before)

    @legacy_question_store()
    def test_stopped_list_rewrites_keep_prior_questions_and_ask_retry_registers_once(self) -> None:
        for action in ("ask", "mark-important", "questions"):
            with self.subTest(action=action):
                self.write_open_for("example", {"since": "2026-10-06T08:00", "text": "Reminder"},
                                    {"since": "2026-10-06T08:00", "text": "unit question?", "question": "Keep the layout?",
                                     "asked_by": "alpha"})
                path = self.outstanding()
                history = path.with_suffix(".history.jsonl")
                before = path.read_bytes()
                command = (("ask", "--text", "new question?", "--ask", "Try the new layout?", "--unit", "alpha")
                           if action == "ask" else ("mark-important", "--item", "Reminder")
                           if action == "mark-important" else
                           ("questions", "--state", str(self.question_state(["Reminder", "New reminder"]))))
                real_replace = os.replace

                def stop(source: Path, destination: Path) -> None:
                    target = Path(destination)
                    if target == path or (action == "ask" and target.suffix == ".md"
                                          and "record_type: question" in Path(source).read_text()):
                        raise OSError("question list replacement stopped")
                    real_replace(source, destination)

                with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Try the new layout?")):
                    with mock.patch.object(os, "replace", side_effect=stop):
                        failed = self.run_command(*command)
                    self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
                    self.assertIn("question list replacement stopped", failed.stdout)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertEqual([item.text for item in self.read_items(path)], ["Reminder", "unit question?"])
                    if action == "ask":
                        self.assertFalse(history.exists())
                    retried = self.run_command(*command)
                self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
                saved = self.open_rows()
                unit_question = next(item for item in saved if item["text"] == "unit question?")
                self.assertEqual((unit_question["question"], unit_question["asked_by"]),
                                 ("Keep the layout?", self.fixture_staff_id("alpha")))
                if action == "ask":
                    self.assertEqual(sum(item["text"] == "new question?" for item in saved), 1)
                    entries = [cast(dict[str, object], json.loads(line)) for line in history.read_text().splitlines()]
                    matching = [item for item in entries if item["text"] == "new question?"]
                    self.assertEqual(len(matching), 1)
                    self.assertEqual(matching[0]["question"], "Try the new layout?")
                elif action == "mark-important":
                    self.assertEqual(next(item for item in saved if item["text"] == "Reminder")["urgency"], "user")
                else:
                    self.assertEqual([item["text"] for item in saved], ["Reminder", "New reminder", "unit question?"])

    def test_question_history_replacement_failure_preserves_history_and_open_list(self) -> None:
        self.write_open_for("example", {"since": "2026-10-06T08:00", "text": "Reminder"})
        path = self.outstanding()
        history = path.with_suffix(".history.jsonl")
        _ = history.write_text(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "text": "Earlier registration"}) + "\n")
        before = path.read_bytes(), history.read_bytes()
        real_replace = os.replace

        def stop(source: Path, destination: Path) -> None:
            if Path(destination) == history:
                raise KeyboardInterrupt
            real_replace(source, destination)

        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Retry it?")):
            with mock.patch.object(os, "replace", side_effect=stop), self.assertRaises(KeyboardInterrupt):
                _ = self.run_ask("retry?", "Retry it?", "alpha")
            self.assertEqual((path.read_bytes(), history.read_bytes()), before)
            _ = self.run_ask("retry?", "Retry it?", "alpha")
        self.assertEqual([item.text for item in self.read_items(path)], ["Reminder", "retry?"])
        entries = [cast(dict[str, object], json.loads(line)) for line in history.read_text().splitlines()]
        self.assertEqual([item["text"] for item in entries], ["Earlier registration", "retry?"])

    def test_stopped_report_replacement_preserves_report_and_rerun_updates_it(self) -> None:
        reports = self.outstanding().parent.parent / "reports" / self.outstanding().name
        reports.parent.mkdir(parents=True)
        _ = reports.write_text('[{"text":"Earlier report","until":"2026-10-17T09:00"}]\n')
        before = reports.read_bytes()
        state = self.root / "judgment.json"
        replacement = [{"text": "Updated report", "until": "2026-10-18T09:00"}]
        _ = state.write_text(json.dumps({"report_to_user": replacement}))
        real_replace = os.replace

        def stop(source: Path, destination: Path) -> None:
            if Path(destination) == reports:
                raise KeyboardInterrupt
            real_replace(source, destination)

        with mock.patch.object(os, "replace", side_effect=stop), self.assertRaises(KeyboardInterrupt):
            _ = self.run_command("questions", "--state", str(state))
        self.assertEqual(reports.read_bytes(), before)
        retried = self.run_command("questions", "--state", str(state))
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertEqual(json.loads(reports.read_text()), replacement)

    def test_questions_state_updates_outstanding_only_when_open_items_are_present(self) -> None:
        outstanding = self.outstanding()
        saved = [{"since": "2026-10-01T08:00", "text": "review colors"}]
        _ = outstanding.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
        before = outstanding.read_bytes()
        state = self.root / "judgment.json"
        _ = state.write_text(json.dumps({"units": []}), encoding="utf-8")
        absent = self.run_command("questions", "--state", str(state))
        self.assertEqual(absent.returncode, 0, absent.stdout + absent.stderr)
        self.assertEqual(outstanding.read_bytes(), before)
        _ = state.write_text(json.dumps({"open_for_user": ["review colors"]}), encoding="utf-8")
        retained = self.run_command("questions", "--state", str(state))
        self.assertEqual(retained.returncode, 0, retained.stdout + retained.stderr)
        entries = cast(list[dict[str, str]], json.loads(outstanding.read_text(encoding="utf-8")))
        self.assertEqual(entries[0]["since"], "2026-10-01T08:00")
        _ = state.write_text(json.dumps({"open_for_user": []}), encoding="utf-8")
        cleared = self.run_command("questions", "--state", str(state))
        self.assertEqual(cleared.returncode, 0, cleared.stdout + cleared.stderr)
        self.assertEqual(json.loads(outstanding.read_text(encoding="utf-8")), [])

    def test_questions_state_replaces_reports_only_when_report_to_user_is_present(self) -> None:
        written = self.outstanding().parent.parent / "reports" / self.outstanding().name
        state = self.root / "judgment.json"
        report = {"text": "hanadocs is back", "until": "2026-10-17T09:00"}
        _ = state.write_text(json.dumps({"report_to_user": [report]}), encoding="utf-8")
        saved = self.run_command("questions", "--state", str(state))
        self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
        self.assertEqual(json.loads(written.read_text(encoding="utf-8")), [report])
        _ = state.write_text(json.dumps({"units": []}), encoding="utf-8")
        kept = self.run_command("questions", "--state", str(state))
        self.assertEqual(kept.returncode, 0, kept.stdout + kept.stderr)
        self.assertEqual(json.loads(written.read_text(encoding="utf-8")), [report])
        for bad in ([{"text": "x", "until": "tomorrow"}], [{"text": "", "until": "2026-10-17T09:00"}],
                    [{"text": "x", "until": "2026-10-17T09:00", "question": "?"}], "x"):
            with self.subTest(bad=bad):
                _ = state.write_text(json.dumps({"report_to_user": bad}), encoding="utf-8")
                refused = self.run_command("questions", "--state", str(state))
                self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
                self.assertIn("report_to_user", refused.stdout)
        self.assertEqual(json.loads(written.read_text(encoding="utf-8")), [report])

    def test_questions_records_only_new_questions_and_prunes_history_older_than_two_days(self) -> None:
        outstanding = self.outstanding()
        _ = outstanding.write_text(json.dumps([{"since": "2026-10-01T08:00", "text": "Choose a compiler."}]))
        now = datetime.now(timezone.utc)
        history = outstanding.with_suffix(".history.jsonl")
        records = [QuestionRegistration(time=(now - timedelta(hours=49)).isoformat(), text="Expired question?"),
                   QuestionRegistration(time=(now - timedelta(hours=1)).isoformat(), text="Recent question?")]
        _ = history.write_text("\n".join(json.dumps(item) for item in records) + "\n")
        state = self.root / "judgment.json"
        _ = state.write_text(json.dumps({"open_for_user": ["Choose a compiler.", "Approve the release."]}))
        for _ in range(2):
            result = self.run_command("questions", "--state", str(state))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        saved = [cast(QuestionRegistration, json.loads(line)) for line in history.read_text().splitlines()]
        self.assertEqual([item["text"] for item in saved], ["Recent question?", "Approve the release."])
        self.assertEqual(saved[0], records[1])
        stamp = datetime.fromisoformat(saved[1]["time"])
        self.assertIsNotNone(stamp.tzinfo)
        self.assertGreaterEqual(stamp, now)

    def test_questions_keeps_registration_history_when_the_question_closes(self) -> None:
        outstanding = self.outstanding()
        state = self.root / "judgment.json"
        _ = state.write_text(json.dumps({"open_for_user": ["Would you retry the build?"]}))
        opened = self.run_command("questions", "--state", str(state))
        self.assertEqual(opened.returncode, 0, opened.stdout + opened.stderr)
        history = outstanding.with_suffix(".history.jsonl")
        before = history.read_bytes()
        _ = state.write_text(json.dumps({"open_for_user": []}))
        closed = self.run_command("questions", "--state", str(state))
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.assertEqual(json.loads(outstanding.read_text()), [])
        self.assertEqual(history.read_bytes(), before)
        saved = cast(QuestionRegistration, json.loads(before.decode().strip()))
        self.assertEqual(saved["text"], "Would you retry the build?")
        self.assertIsNotNone(datetime.fromisoformat(saved["time"]).tzinfo)

    def test_questions_rejects_bad_deferred_item_before_writing_outstanding(self) -> None:
        outstanding = self.outstanding()
        _ = outstanding.write_text('[{"since":"2026-10-01T08:00","text":"review colors"}]\n', encoding="utf-8")
        before = outstanding.read_bytes()
        state = self.root / "judgment.json"
        _ = state.write_text(json.dumps({"open_for_user": [{"text": "choose layout", "after": "tomorrow"}]}), encoding="utf-8")
        result = self.run_command("questions", "--state", str(state))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("questions: failed", result.stdout)
        self.assertEqual(outstanding.read_bytes(), before)

    def test_title_words_do_not_block_questions_or_the_model_review(self) -> None:
        outstanding = self.outstanding()
        _ = outstanding.write_text('[{"since":"2026-10-01T08:00","text":"free the cargo-berth on the Mac"}]\n',
                                   encoding="utf-8")
        state = self.root / "judgment.json"
        _ = state.write_text(json.dumps({"open_for_user": ["free the cargo-berth on the Mac", "review colors"]}),
                             encoding="utf-8")
        kept = self.run_command("questions", "--state", str(state))
        self.assertEqual(kept.returncode, 0, kept.stdout + kept.stderr)
        self.assertNotIn("questions: reword", kept.stdout)
        entries = cast(list[dict[str, str]], json.loads(outstanding.read_text(encoding="utf-8")))
        self.assertEqual([entry["text"] for entry in entries], ["free the cargo-berth on the Mac", "review colors"])
        _ = state.write_text(json.dumps({"open_for_user": ["review colors", "release the writers"]}), encoding="utf-8")
        replaced = self.run_command("questions", "--state", str(state))
        self.assertEqual(replaced.returncode, 0, replaced.stdout + replaced.stderr)
        entries = cast(list[dict[str, str]], json.loads(outstanding.read_text(encoding="utf-8")))
        self.assertEqual([entry["text"] for entry in entries], ["review colors", "release the writers"])

        title = "Do writers see the new button?"
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted(title)) as reviewer:
            filed = self.run_command("ask", "--ask", title)
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        reviewer.assert_called_once_with(review.QuestionKey(self.fixture_owner_name(), title), title,
                                         console_kind="question")

    def assert_staff_question_review(self, selection: tuple[str, str], asker: staff.StaffId) -> None:
        title = "Show the new layout?"
        context = "The current layout hides the date."
        recommendation = "Show the date next to the title so it is easy to see."
        yes = "Yes: Show the date next to the title."
        no = "No: Keep the date in the details."
        args = ["ask", *selection, "--ask", title, "--context", context, "--recommend", recommendation,
                "--choice", yes, "--choice", no]
        verdict = review.QuestionAwaitingFacts("", ("Where does the date appear now?",))
        with mock.patch.object(review, "review_question", return_value=verdict) as reader:
            result = invoke_cli(registration, registration.main, args, self.env, self.checkout, production_state=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("Where does the date appear now?", result.stdout)
        self.assertEqual(self.open_rows(), [])
        words = f"{title}\n\n{context}\n\nRecommended: {recommendation}\n\nChoices:\n- {yes}\n- {no}"
        reader.assert_called_once_with(review.QuestionKey(self.fixture_owner_name(), title), words,
                                       console_kind="question")

        with mock.patch.object(review, "review_question") as repeated:
            result = invoke_cli(registration, registration.main, args, self.env, self.checkout, production_state=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        repeated.assert_not_called()
        saved, = self.open_rows()
        self.assertEqual(saved["asked_by"], asker)

    def test_unit_question_reaches_the_model(self) -> None:
        unit = self.fixture_staff_id("model-check-unit")
        self.assert_staff_question_review(("--unit", unit), unit)

    def test_showrunner_question_reaches_the_model(self) -> None:
        self.assert_staff_question_review(("--production", self.fixture_owner_name()), self.owner_id)

    def test_questions_uses_the_console_check_before_filing_a_new_question(self) -> None:
        title = "Keep the layout?"
        body = "Read ../notes/proof. Keep the layout?"
        state = self.question_state([{"text": title, "question": body}])
        draft = f"## {title}\n\n{body}"
        refused = review.QuestionReviewFailed(draft, ("Name the screen.",))
        with mock.patch.object(review, "review_question", return_value=refused) as reader:
            result = self.run_command("questions", "--state", str(state))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("omit-file-path: ../notes/proof", result.stdout)
        self.assertIn("Name the screen.", result.stdout)
        reader.assert_called_once_with(review.QuestionKey(self.fixture_owner_name(), title), draft, console_kind="question")
        self.assertEqual(self.open_rows(), [])

        body = "The labels stay visible. Keep the layout?"
        state = self.question_state([{"text": title, "question": body}])
        with mock.patch.object(review, "review_question") as reader:
            result = self.run_command("questions", "--state", str(state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        reader.assert_not_called()
        self.assertEqual(self.open_rows()[0]["question"], body)

    def test_questions_store_what_waits_on_the_user_and_print_one_line(self) -> None:
        outstanding = self.outstanding()
        _ = outstanding.write_text('[{"since":"2026-10-01T08:00","text":"choose layout"}]')
        state = self.root / "judgment.json"
        _ = state.write_text(json.dumps({"open_for_user": [
            "review colors", {"text": "choose layout", "after": "2099-01-01T08:00"}]}), encoding="utf-8")
        stored = self.run_command("questions", "--state", str(state))
        self.assertEqual(stored.returncode, 0, stored.stdout + stored.stderr)
        # The reply carries no footer: the user reads the counts in the status line.
        self.assertEqual(stored.stdout.strip(), "questions: ok — recorded")
        entries = cast(list[dict[str, str]], json.loads(outstanding.read_text(encoding="utf-8")))
        self.assertEqual([entry["text"] for entry in entries], ["review colors", "choose layout"])
        self.assertEqual(entries[1]["after"], "2099-01-01T08:00")
        before = outstanding.read_bytes()
        _ = state.write_text(json.dumps({"units": []}), encoding="utf-8")
        kept = self.run_command("questions", "--state", str(state))
        self.assertEqual(kept.stdout.strip(), "questions: ok — recorded")
        self.assertEqual(outstanding.read_bytes(), before)
        _ = state.write_text(json.dumps({"open_for_user": [{"text": "choose layout", "after": "tomorrow"}]}),
                             encoding="utf-8")
        bad = self.run_command("questions", "--state", str(state))
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)
        self.assertIn("questions: failed", bad.stdout)
        self.assertEqual(outstanding.read_bytes(), before)

    def test_questions_store_a_level_and_keep_the_users_mark(self) -> None:
        outstanding = self.outstanding()
        _ = outstanding.write_text('[{"since":"2026-10-01T08:00","text":"choose layout","urgency":"user",'
                                   + '"marked":"2026-10-01T09:00"},{"since":"2026-10-01T08:00","text":"merge before the demo"}]')
        state = self.root / "judgment.json"
        _ = state.write_text(json.dumps({"open_for_user": [
            {"text": "choose layout", "urgency": "later"},
            {"text": "merge before the demo", "urgency": "soon", "due": "2026-10-09T12:00", "follows": "choose layout"},
        ]}), encoding="utf-8")
        with mock.patch.dict(os.environ, self.env):
            parsed = registration.judgment_state(state, "questions")
        self.assertIsInstance(parsed.outstanding, registration.ReplaceOutstanding)
        stored = self.run_command("questions", "--state", str(state))
        self.assertEqual(stored.returncode, 0, stored.stdout + stored.stderr)
        entries = cast(list[dict[str, str]], json.loads(outstanding.read_text(encoding="utf-8")))
        self.assertEqual({key: entries[0].get(key) for key in ("urgency", "marked")},
                         {"urgency": "user", "marked": "2026-10-01T09:00"})
        self.assertEqual({key: entries[1].get(key) for key in ("urgency", "due", "follows")},
                         {"urgency": "soon", "due": "2026-10-09T12:00", "follows": "choose layout"})
        _ = state.write_text(json.dumps({"open_for_user": [{"text": "choose layout", "urgency": "soon"}]}),
                             encoding="utf-8")
        bad = self.run_command("questions", "--state", str(state))
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)


if __name__ == "__main__":
    _ = unittest.main()
