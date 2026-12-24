"""Registration behavior against a private seeded fixture."""

from __future__ import annotations
from scripts.production.question_test_support import legacy_question_store
from scripts.lint.memory_test_support import config_environment, copy_config_fixture

import json
import io
import fcntl
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from datetime import datetime
from typing import IO, cast, final, override
from unittest import mock
from zoneinfo import ZoneInfo
from uuid import uuid4

from scripts.production import session_staff, staff, showrunners
from scripts.production.production_doc import read_production
from scripts.agents import shutdown
from scripts.agents import remote
from scripts.production.rename_test_support import RenameDisplays
from scripts.production.cli_fixture import production_paths
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, showrunner_relationship
from scripts.production.update_registration_test_support import RegistrationFixture, review, registration
from scripts.console_text.test_support import ConsoleEditingReviewer, real_review_question, rewriting_reader, using_console_reviewer

from scripts.production import footer_counts
from scripts.production import next_item
from scripts.production import tidy_wrapped
from scripts.hooks import showrunner_footer
from scripts.production.cli_fixture import invoke_cli
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.review_links import change_browser, change_page
from scripts.statusline import counts_row
from scripts.lib import peer_reach, urgency
from scripts.lint.memory_test_support import write_config_fixture


class ProducerQuestionTests(RegistrationFixture):
    producer: staff.StaffRow = staff.StaffRow(staff.StaffId(""), "producer", "", staff.StaffRoot(), current_session=staff.StaffId(""))

    @override
    def setUp(self) -> None:
        super().setUp()
        self.producer = fixture_member("producer", name="dwight")
        listing = self.root / "reviews/change-review - example.md"
        _ = self.doc.write_text(self.doc.read_text() + f"- **Change review:** `{listing}`\n")
        config = self.root / "config"
        _ = copy_config_fixture(Path(__file__).parents[2] / 'config', config)
        settings = config / "review_links.conf"
        _ = write_config_fixture(settings)
        self.env.update({"CLAUDE_CODE_SESSION_ID": self.producer.current_session, "CODEX_THREAD_ID": "",
                         "CHANGE_REVIEW_DIR": str(self.root / "reviews"), "REVIEW_LINKS_ROOT": str(self.root / "links"),
                         "CONF_DIR": str(config)})
        self.enterContext(mock.patch.dict(os.environ, self.env))

    def file_question(self, title: str = "Choose the next project") -> None:
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted(title + "?")):
            result = invoke_cli(registration, registration.main, ["ask", "--text", title, "--ask", title + "?"],
                                self.env, self.checkout, production_state=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_producers_file_reviewed_questions_without_a_production(self) -> None:
        self.env["USER_ZONE"] = "Asia/Taipei"
        for name in ("dwight", "morty", "brain"):
            with self.subTest(name=name):
                self.producer = fixture_member("producer", name=name)
                self.env.update({"CLAUDE_CODE_SESSION_ID": "" if name == "brain" else self.producer.current_session,
                                 "CODEX_THREAD_ID": self.producer.current_session if name == "brain" else ""})
                self.file_question(name)
                identities = registration.QuestionStaff.read()
                records = registration.question_records_for_document(self.producer, identities)
                self.assertEqual(len(records), 1)
                question = records[0]
                self.assertEqual((question.owner, question.asker), (self.producer.id, self.producer.id))
                self.assertTrue(registration.list_question_path(question.path))
                self.assertEqual(question.item.get("reviewed"), name + "?")
                self.assertTrue(question.item["since"].endswith("+00:00"))
                self.assertFalse(list((self.root / "issues").glob("question-*.md")))

    def test_producer_questions_use_the_existing_review_and_caller_rules(self) -> None:
        held = review.QuestionAwaitingFacts("Which project?", ("Give the project names.",))
        with mock.patch.object(review, "review_question", return_value=held):
            result = invoke_cli(registration, registration.main, ["ask", "--ask", "Which project?"],
                                self.env, self.checkout, production_state=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("question held for review", result.stdout)
        self.assertFalse(list((self.state / "showrunner" / self.producer.id).glob("questions/*.md")))
        for kind in ("showrunner", "unit"):
            member = next(row for row in staff.snapshot().rows if row.kind == kind)
            environment = {**self.env, "CLAUDE_CODE_SESSION_ID": member.current_session}
            with mock.patch.object(review, "review_question", side_effect=AssertionError("No review without an owner")):
                result = invoke_cli(registration, registration.main, ["ask", "--ask", "Which project?"],
                                    environment, self.checkout, production_state=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("pass --unit", result.stdout)

    def use_console_verdicts(self, *failed_lines: tuple[str, ...]) -> None:
        replies = iter(failed_lines)

        def judge(*_args: object, prompt: str, **_options: object) -> review.StructuredCall:
            request = cast(dict[str, object], json.loads(prompt.split("\n", 2)[2]))
            pending = cast(dict[str, object], request["parts"])
            parts: list[dict[str, object]] = [
                {"number": int(number), "questions": [], "failed_rules": []} for number in pending
            ]
            return review.StructuredCall("sonnet", review.StructuredAnswer({
                "draft": {"questions": [], "failed_rules": [
                    {"rule": "console-standard-4", "quote": line} for line in next(replies)
                ]},
                "parts": parts,
            }))

        def runner(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            text = "Question rules" if argv[0] == "zsh" else "agent=sonnet effort=high"
            return subprocess.CompletedProcess(argv, 0, text, "")

        def question_review(key: review.QuestionKey, draft: str, *, console_kind: str) -> review.QuestionOutcome:
            return real_review_question(key, draft, runner=runner, console_kind=console_kind)

        self.env["NOTIFY_STATE_DIR"] = str(self.state / "notify")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.env)))
        _ = self.enterContext(mock.patch.object(review, "GUIDE", self.root))
        _ = self.enterContext(mock.patch.object(review, "reviewer_environment", return_value=({}, "claude2")))
        _ = self.enterContext(mock.patch.object(review, "reviewer_binary",
                                                return_value=review.ResolvedReviewerBinary(self.root / "claude")))
        _ = self.enterContext(mock.patch.object(review, "structured_call", side_effect=judge))
        _ = self.enterContext(mock.patch.object(review, "review_question", side_effect=question_review))

    def ask_with_review(self, *args: str) -> subprocess.CompletedProcess[str]:
        return invoke_cli(registration, registration.main, ["ask", *args], self.env, self.checkout,
                          production_state=True)

    def test_ask_accepts_a_revised_title_after_one_model_refusal(self) -> None:
        initial = "Try again?"
        revised = "Retry the download?"
        self.use_console_verdicts((initial,))

        first = self.ask_with_review("--ask", initial, "--item", "The download stopped.")
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        self.assertIn(f"console-standard-4: {initial}", first.stdout)
        second = self.ask_with_review("--revise-title", initial, "--ask", revised, "--item", "The download stopped.")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("filed question: " + revised, second.stdout)

    def test_ask_accepts_a_revised_body_after_one_model_refusal(self) -> None:
        title = "Try again?"
        initial = "The first file is new."
        revised = "The first file is incomplete."
        self.use_console_verdicts((initial,))

        first = self.ask_with_review("--ask", title, "--item", initial)
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        self.assertIn(f"console-standard-4: {initial}", first.stdout)
        second = self.ask_with_review("--ask", title, "--item", revised)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn(revised, second.stdout)

    def test_held_ask_names_the_current_title_in_the_retry_hint(self) -> None:
        title = "Downloads"
        asked = "Retry the download?"
        self.use_console_verdicts((asked,))

        result = self.ask_with_review("--text", title, "--ask", asked, "--item", "The download stopped.")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("To change the title on a retry, pass --revise-title 'Downloads'.", result.stdout)

    def test_ask_gives_each_draft_its_own_refusal(self) -> None:
        self.use_console_verdicts(("Try again?",), ("Retry the download?",))
        for title in ("Try again?", "Retry the download?"):
            arguments = ("--ask", title, "--item", "The download stopped.")
            first = self.ask_with_review(*arguments)
            self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
            self.assertIn(f"console-standard-4: {title}", first.stdout)
            second = self.ask_with_review(*arguments)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertIn("filed question: " + title, second.stdout)

    def test_the_producer_page_count_and_next_share_the_question_store(self) -> None:
        self.file_question()
        status = change_page.DeliveryStatus(self.root / "links")
        browser = change_page.ReviewBrowser("producer-test", kind="questions")
        prepared = change_browser.prepare(browser, status)
        self.assertEqual([question.tab for question in prepared.questions], ["dwight"])
        body = change_browser.render(browser, status).decode()
        self.assertIn('data-tab="dwight"', body)
        self.assertIn('value="dwight">dwight (1)</option>', body)
        self.assertIn('name="outcome" value="answer"', body)
        self.assertNotIn("No showrunner owns this question.", body)
        instance = self.state / "notifier" / f"showrunner-{self.producer.id}"
        sources: list[Path] = []
        self.assertEqual(counts_row.row(instance, sources, require_complete=True), ("Review: 1 question", ""))
        question = prepared.questions[0].record
        self.assertIn(question.path, sources)
        self.assertIn("Choose the next project?", next_item.show("question", urgency.URGENT, None))
        _ = fixture_list_producer()
        _ = staff.rename(self.producer.id, "renamed-dwight")
        self.assertEqual([question.tab for question in change_browser.prepare(browser, status).questions], ["renamed-dwight"])

    def test_producer_answers_use_the_current_session_and_recover_after_restart(self) -> None:
        for recovery in (False, True):
            with self.subTest(recovery=recovery):
                title = f"Project choice {recovery}"
                self.file_question(title)
                status = change_page.DeliveryStatus(self.root / "links")
                browser = change_page.ReviewBrowser("producer-test", kind="questions")
                question = next(item for item in change_browser.prepare(browser, status).questions if item.record.item["text"] == title)
                delivery, answer = change_browser.submit_question(question, "answer", "Choose the first project.", status)
                self.assertEqual(answer, "Choose the first project.")
                current = staff.by_id(self.producer.id)
                assert current is not None
                replacement = staff.StaffId(fixture_runtime_id(f"producer-answer-{recovery}"))
                _ = staff.update_current_session(current.current_session, replacement)
                self.env["CLAUDE_CODE_SESSION_ID"] = replacement
                calls: list[tuple[str, str]] = []
                delivery_key = change_page.review_delivery_key(delivery.page.review_list, delivery.row, delivery.attempt)

                def sender(recipient: str, name: str, message: str, *, key: str,
                           recipient_key: str, **_options: bool) -> None:
                    del name
                    self.assertEqual((key, recipient_key), (delivery_key, self.producer.id))
                    calls.append((recipient, message))

                with mock.patch.object(change_page, "send_message", side_effect=sender):
                    if recovery:
                        change_page.recover_question_answers(change_page.DeliveryStatus(self.root / "links"))
                    else:
                        change_page.deliver(delivery, status)
                self.assertEqual([recipient for recipient, _ in calls], [f"session:{replacement}"])
                self.assertTrue(all("Choose the first project." in message for _, message in calls))
                self.assertEqual(status.slots(delivery.page, delivery.row).intents(), ())
                self.assertEqual(registration.question_records_for_document(self.producer, registration.QuestionStaff.read())[-1].status,
                                 "closed")

    def test_producer_delivery_exhaustion_alerts_the_configured_showrunner(self) -> None:
        runner = staff.snapshot().by_id(self.owner_id)
        assert runner is not None
        settings = self.root / "config" / "review_links.conf"
        _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, runner.id)
        _ = write_config_fixture(settings, "unrouted_alert_recipient=unrouted-alerts\n")
        self.file_question()
        status = change_page.DeliveryStatus(self.root / "links")
        browser = change_page.ReviewBrowser("producer-test", kind="questions")
        question = change_browser.prepare(browser, status).questions[0]
        delivery, _ = change_browser.submit_question(question, "answer", "Choose the first project.", status)
        calls: list[str] = []
        keys: list[str] = []

        def sender(recipient: str, name: str, message: str, *, key: str, recipient_key: str, **_options: str) -> None:
            del name
            alert = "delivery needs attention" in message
            target = runner if alert else self.producer
            self.assertEqual((recipient, recipient_key), (f"session:{target.current_session}", target.id))
            calls.append(message)
            keys.append(key)
            if not alert:
                raise RuntimeError("fixture sender unavailable")

        with mock.patch.object(change_page, "send_message", side_effect=sender):
            change_page.deliver(delivery, status)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(keys[0], keys[-1])
        self.assertIn("Tries: 1", calls[-1])
        self.assertIn("Choose the first project.", calls[-1])


class RegistrationTests(RegistrationFixture):
    def test_unreadable_timer_reports_without_rewriting_a_legacy_prompt(self) -> None:
        timer = self.state / "notifier" / f"showrunner-{self.owner_id}"
        timer.mkdir(parents=True)
        _ = (timer / "conf").write_bytes(b"TARGET=\xff\n")
        prompt = self.state / "showrunner" / self.owner_id / "prompt.txt"
        prompt.parent.mkdir(parents=True)
        _ = prompt.write_text("old prompt\n")
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            lookup = showrunners.timer_scratch(self.owner_id, record=staff.snapshot())
        self.assertIsInstance(lookup, showrunners.TimerConfigurationUnreadable)

        result = self.run_command("log", "adopt the prompt")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn("timer configuration unreadable", result.stderr)
        self.assertIn("decode", result.stderr)
        self.assertEqual(prompt.read_text(), "old prompt\n")
        self.assertNotIn("rewrote", result.stdout)

    def test_start_and_resume_retarget_only_updates_and_retire_old_session(self) -> None:
        doc_bytes = self.doc.read_bytes()
        first = self.run_command("register")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("register: ok", first.stdout)
        initial_calls = self.notifier_calls()
        self.assertEqual(len([call for call in initial_calls if call[:2] == ["new", f"showrunner-{self.fixture_staff_id()}"]]), 1)
        updates = next(call for call in initial_calls if call[:2] == ["new", f"showrunner-{self.fixture_staff_id()}"])
        self.assertEqual(updates[updates.index("--to") + 1], f"session:{self.fixture_staff_id()}")
        self.assertEqual(updates[updates.index("--prompt") + 1], "scheduled")
        self.assertNotIn("--prompt-file", updates)
        self.assertNotIn("--from", updates)
        self.assertFalse((self.state / "showrunner" / self.owner_id / "prompt.txt").exists())
        self.assertIn("automatic reports are off", first.stdout)
        for instance in ("stall-watch",):
            self.assertEqual(len([call for call in initial_calls if call[:2] == ["new", instance]]), 1)

        new_env = {**self.env, "CLAUDE_CODE_SESSION_ID": "resume-session-id"}
        resumed = self.run_command("register", "--session", "resumed-showrunner", env=new_env)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        repeated = self.run_command("register", "--session", "resumed-showrunner", env=new_env)
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        # The showrunner's name is written nowhere: no registry, no doc line, no commit.
        self.assertFalse(self.config.exists())
        self.assertEqual(self.doc.read_bytes(), doc_bytes)
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")
        calls = self.notifier_calls()
        self.assertEqual(len([call for call in calls if call[:2] == ["new", f"showrunner-{self.fixture_staff_id()}"]]), 3)
        updates = [call for call in calls if call[:2] == ["new", f"showrunner-{self.fixture_staff_id()}"]]
        self.assertEqual([call[call.index("--to") + 1] for call in updates],
                         [f"session:{self.fixture_staff_id()}"] * 3)
        for instance in ("stall-watch",):
            self.assertEqual(len([call for call in calls if call[:2] == ["new", instance]]), 1)

    def test_on_demand_keeps_a_stopped_timer_as_the_showrunners_record(self) -> None:
        first = self.run_command("register")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        doc = self.doc.read_text(encoding="utf-8")
        _ = self.doc.write_text(doc.replace("- **Updates:** every 15 minutes", "- **Updates:** on demand"),
                                encoding="utf-8")
        _ = self.git("commit", "-qam", "reports on demand")
        before = len(self.notifier_calls())
        resumed = self.run_command("register")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertIn(f"register: ok — showrunner-{self.fixture_staff_id()} registered; automatic reports are off", resumed.stdout)
        calls = self.notifier_calls()[before:]
        self.assertIn(["new", f"showrunner-{self.fixture_staff_id()}"], [call[:2] for call in calls])
        self.assertIn(["stop", f"showrunner-{self.fixture_staff_id()}"], calls)
        self.assertNotIn(["remove", f"showrunner-{self.fixture_staff_id()}"], calls)
        self.assertEqual((self.state / f"instance-showrunner-{self.fixture_staff_id()}").read_text(encoding="utf-8"), "stopped")
        again = self.run_command("register")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        # A re-register retargets the timer and stops it again, so it stays stopped.
        self.assertEqual([call[0] for call in self.notifier_calls()[before + len(calls):]],
                         ["new", "stop", "status"])
        self.assertEqual((self.state / f"instance-showrunner-{self.fixture_staff_id()}").read_text(encoding="utf-8"), "stopped")

    def test_a_new_production_with_no_updates_line_starts_quiet(self) -> None:
        doc = self.doc.read_text(encoding="utf-8")
        _ = self.doc.write_text(doc.replace("- **Updates:** every 15 minutes\n", ""), encoding="utf-8")
        _ = self.git("commit", "-qam", "no Updates line")
        first = self.run_command("register")

        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn(f"register: ok — showrunner-{self.fixture_staff_id()} registered; automatic reports are off", first.stdout)
        self.assertEqual((self.state / f"instance-showrunner-{self.fixture_staff_id()}").read_text(encoding="utf-8"), "stopped")
        self.assertNotIn("footer", first.stdout)

    def test_a_legacy_interval_keeps_the_registration_stopped(self) -> None:
        doc = self.doc.read_text(encoding="utf-8")
        _ = self.doc.write_text(doc.replace("every 15 minutes", "every 20 minutes"), encoding="utf-8")
        _ = self.git("commit", "-qam", "every 20 minutes")

        result = self.run_command("register")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        updates = next(call for call in self.notifier_calls() if call[:2] == ["new", f"showrunner-{self.fixture_staff_id()}"])
        self.assertEqual(updates[updates.index("--every") + 1], str(registration.DEFAULT_MINUTES))
        self.assertIn(["stop", f"showrunner-{self.fixture_staff_id()}"], self.notifier_calls())
        self.assertIn("automatic reports are off", result.stdout)

    def test_register_requires_the_environment_session_id(self) -> None:
        without_id = {key: value for key, value in self.env.items() if key != "CLAUDE_CODE_SESSION_ID"}
        missing_id = self.run_command("register", "--session", "first-showrunner", env=without_id)
        self.assertEqual(missing_id.returncode, 2)
        self.assertIn("register: failed", missing_id.stdout + missing_id.stderr)
        self.assertEqual(self.notifier_calls(), [])
        self.assertFalse(self.config.exists())
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")

    def test_live_registration_uses_the_codex_thread_without_a_claude_session(self) -> None:
        owner = staff.snapshot().by_id(self.owner_id)
        assert owner is not None
        claude = self.run_command("register", env={**self.env, "CLAUDE_CODE_SESSION_ID": owner.current_session,
                                                   "CODEX_THREAD_ID": ""})
        self.assertEqual(claude.returncode, 0, claude.stdout + claude.stderr)
        self.assertEqual(staff.snapshot().by_id(owner.id), owner)
        environment = {**self.env, "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": owner.current_session}
        for _ in range(2):
            result = self.run_command("register", env=environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(staff.snapshot().by_id(owner.id), replace(
                owner, ownership=staff.RecordedOwnership(1, "codex", remote.local_machine())))
        updates = [call for call in self.notifier_calls() if call[:2] == ["new", f"showrunner-{owner.id}"]]
        self.assertTrue(all("--test-role" not in call for call in updates))

    def test_test_role_registration_uses_the_codex_thread_without_a_claude_session(self) -> None:
        from scripts.production.staff_test_support import use_test_tree

        row = staff.by_id(self.owner_id)
        assert row is not None
        owner = staff.rename(use_test_tree(row).id, f"fixture-{uuid4().hex[:8]}-showrunner")
        environment = {**self.env, "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": owner.current_session}
        result = self.run_command("register", env=environment)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        current = staff.resolve_owner(staff.snapshot(), owner.id)
        assert isinstance(current, staff.StaffOwner)
        self.assertEqual(current.native_address, f"codex:{owner.current_session}")
        self.assertEqual(current.host, remote.local_machine())
        calls = self.notifier_calls()
        updates = next(call for call in calls if call[:2] == ["new", f"showrunner-{owner.id}"])
        self.assertEqual(updates[updates.index("--to") + 1], f"session:{owner.id}")
        self.assertEqual(updates[updates.index("--test-role") + 1], owner.kind)
        self.assertIn(["stop", f"showrunner-{owner.id}"], calls)

    def test_register_refuses_dirty_production_doc_without_side_effects(self) -> None:
        with self.doc.open("a", encoding="utf-8") as output:
            _ = output.write("\nA local note.\n")
        before = self.doc.read_bytes()
        result = self.run_command("register", "--session", "resumed-showrunner")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("register: failed — the production doc has uncommitted edits; commit or discard them first", result.stdout)
        self.assertEqual(self.doc.read_bytes(), before)
        self.assertFalse(self.config.exists())
        self.assertEqual(self.notifier_calls(), [])
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")

    def test_register_warns_for_a_session_not_named_for_the_production_and_still_registers(self) -> None:
        record = self.state / "sessions" / f"{os.getpid()}.json"
        _ = record.write_text(json.dumps({"pid": os.getpid(), "sessionId": "current-session-id", "name": "other"}),
                              encoding="utf-8")
        result = self.run_command("register")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("register: warn", result.stdout)
        self.assertNotIn("production example has showrunner other", result.stdout)
        self.assertNotIn("/agents rename example other", result.stdout)
        with mock.patch.dict(os.environ, self.env):
            _ = staff.rename(staff.StaffId(self.owner_id), "renamed-example")
        renamed = self.run_command("register")
        self.assertEqual(renamed.returncode, 0, renamed.stdout + renamed.stderr)
        self.assertNotIn("register: warn", renamed.stdout)
        updates = [call for call in self.notifier_calls() if call[:2] == ["new", f"showrunner-{self.owner_id}"]]
        self.assertEqual([call[call.index("--to") + 1] for call in updates], [f"session:{self.owner_id}"] * 2)
        self.assertIn("register: ok", result.stdout)
        self.assertNotEqual(self.notifier_calls(), [])


@final
class RefusalQuestionTitleTests(unittest.TestCase):
    def test_refusal_title_allows_periods_before_the_question_mark(self) -> None:
        title = "Can the U.S. build run?"
        self.assertEqual(registration.check_refusal_question(title), title)


class QuestionIdentityTests(RegistrationFixture):
    asker_id: staff.StaffId = staff.StaffId("")
    issues: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.env.update(config_environment(self.root / "fixture-config"))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, self.env)))
        self.issues = self.root / "issues"
        self.issues.mkdir(exist_ok=True)
        self.timer("example")
        parent = showrunner_relationship("example")
        self.asker_id = fixture_member("unit", name="alpha", parent=parent.id,
                                       worktree=staff.PresentWorktree(remote.local_machine(), self.root / "alpha")).id

    def file_question(self, title: str = "Choose the layout", question: str = "Keep the layout?") -> None:
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted(question)):
            result = self.run_command("ask", "--text", title, "--ask", question,
                                      "--unit", "alpha")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = self.question_rows()
        self.assertTrue(rows, "The filed question needs a canonical record")
        self.assertEqual(rows[-1]["asked_by"], self.asker_id)

    def question_rows(self, name: str = "example") -> list[dict[str, object]]:
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            records = registration.question_records(read_production(name), registration.QuestionStaff.read())
            return [dict(record.item) for record in records if record.status == "open"]

    @contextmanager
    def forbid_legacy_question_access(self) -> Generator[None]:
        legacy = self.outstanding()
        real_open = Path.open

        def open_file(path: Path, mode: str = "r", buffering: int = -1,
                      encoding: str | None = None, errors: str | None = None,
                      newline: str | None = None) -> IO[str] | IO[bytes]:
            if path == legacy:
                raise AssertionError("A migrated question must use its record")
            return cast(IO[str] | IO[bytes], real_open(path, mode, buffering, encoding, errors, newline))

        with (mock.patch.dict(os.environ, self.env), production_paths(self.env),
              mock.patch.object(Path, "open", open_file)):
            yield

    def migrate(self) -> None:
        migrated = self.run_command("migrate-questions")
        self.assertEqual(migrated.returncode, 0, migrated.stdout + migrated.stderr)
        path = self.outstanding()
        if path.exists():
            self.assertEqual(json.loads(path.read_text()), [])
            path.unlink()

    @legacy_question_store()
    def test_record_commands_use_natedev_on_mac(self) -> None:
        from scripts.direct import plan_tool
        from scripts.production import the_list
        from scripts.review_links import change_page

        title = "/Users/nate/My project"
        self.file_question()
        with production_paths(self.env):
            record, = registration.question_records(read_production("example"), registration.QuestionStaff.read())
        # The old store can contain a path that the current title check refuses.
        _ = record.path.write_text(record.path.read_text().replace("Choose the layout", title))
        before = record.path.read_bytes()
        calls = self.root / "calls"
        fake = self.root / "ssh"
        _ = fake.write_text("""#!/bin/sh
printf '%s\\n' "$@" > "$CALLS"
if [ "$OFFLINE" = yes ]; then echo "natedev unavailable" >&2; exit 255; fi
echo received
echo detail >&2
exit 7
""")
        fake.chmod(0o700)
        env = {**self.env, "ZONE_SSH": str(fake), "CALLS": str(calls), "HOME": str(self.root),
               "CODEX_THREAD_ID": "mac-thread", "CLAUDE_CODE_SESSION_ID": ""}
        answer = ["answer", "--production", "example", "--item", title]
        remote_answer = f"answer --production example --item '{title}'"
        state = self.root / "My state"
        state.touch()
        words = "Use /Users/nate/My project"
        codex, claude = env, {**env, "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "mac-thread"}
        for module, command_main, arguments, expected, caller, offline in (
            (registration, registration.main, answer, remote_answer, codex, False),
            (registration, registration.main, ["questions", "--production", "example", "--state", str(state)],
             f"questions --production example --state '{state}'", codex, False),
            (plan_tool, lambda: plan_tool.main(sys.argv[1:]), ["save", f"--plan={state}", "--item", "L1"],
             f"save '--plan={state}' --item L1", claude, False),
            (change_page, lambda: change_page.main(sys.argv[1:]), ["answer-question", "--item", "question/a/b", "--text", words],
             f"answer-question --item question/a/b --text '{words}'", claude, False),
            (the_list, the_list.main, ["answer", "L1", "--question", "Q1", "--text", words],
             f"answer L1 --question Q1 --text '{words}'", claude, False),
            (registration, registration.main, answer, remote_answer, codex, True),
        ):
            with self.subTest(arguments=arguments, offline=offline), mock.patch.object(staff, "is_owner", return_value=False):
                result = invoke_cli(module, command_main, arguments, {**caller, "OFFLINE": "yes" if offline else "no"},
                                    self.checkout, production_state=True)
                self.assertEqual(record.path.read_bytes(), before)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (255, "", "update_registration: natedev: natedev unavailable. The result is not known. " +
                                  "Read the record before you repeat the command.\n") if offline else (7, "received\n", "detail\n" + (
                                     "natedev cannot read a file of the Mac. Copy the file to natedev and use its path there.\n"
                                     if str(state) in expected else "")))
                names = "CODEX_THREAD_ID=mac-thread CLAUDE_CODE_SESSION_ID=''" if caller is codex else (
                    "CODEX_THREAD_ID='' CLAUDE_CODE_SESSION_ID=mac-thread")
                script = Path(str(module.__file__))
                command = (f'cd / && {names} "$HOME/.claude/scripts/lib/py" '
                           + f'"$HOME/.claude/scripts/{script.parent.name}/{script.name}" {expected}')
                self.assertEqual(calls.read_text().splitlines(), [*peer_reach.ssh_options(), "natedev", command])
                calls.unlink()
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(remote, "other_machine", return_value="natedev"):
            self.assertTrue(env["STAFF_FILE"])
            result = invoke_cli(registration, registration.main, ["open", "--production", "example"], env,
                                self.checkout, production_state=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Keep the layout?", result.stdout)
            self.assertFalse(calls.exists())
        for platform, arguments in (("darwin", ["delivery", "--owner", "example"]), ("linux", answer)):
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                result = invoke_cli(registration, registration.main, arguments, env, self.checkout, production_state=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(calls.exists())
        self.assertEqual(self.question_rows(), [])

    @legacy_question_store()
    def test_migrated_question_commands_never_access_the_legacy_list(self) -> None:
        self.file_question()
        self.migrate()
        with self.forbid_legacy_question_access():
            for command in (("open",), ("next",), ("questions-table",),
                            ("mark-important", "--item", "Choose the layout"),
                            ("questions", "--state", str(self.question_state(["Choose the layout"]))),
                            ("answer", "--item", "Choose the layout")):
                with self.subTest(command=command):
                    result = self.run_command(*command)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.question_rows(), [])

    def test_next_reader_keeps_the_migrated_question_and_its_queue_key(self) -> None:
        legacy = {"since": "2026-10-06T08:00", "text": "Choose the layout",
                                        "question": "Keep the layout?", "reviewed": "Keep the layout?",
                                        "asked_by": "alpha", "urgency": "user"}
        _ = self.outstanding().write_text(json.dumps([legacy]))
        self.migrate()
        with self.forbid_legacy_question_access():
            owner = registration.QuestionStaff.read().owner(self.doc)
            after = next_item.read_queue("question", self.doc)
        self.assertEqual(after.name, f"question-{owner.id}")
        self.assertEqual(len(after.entries), 1)
        self.assertEqual(after.entries[0].key, f"{owner.id}: Choose the layout")
        self.assertEqual(after.entries[0].item,
                         "example [user], since Tue Oct 06 08:00, asked by alpha: Keep the layout?")

    @legacy_question_store()
    def test_footer_counts_read_migrated_records_without_the_legacy_list(self) -> None:
        self.file_question()
        self.migrate()
        with self.forbid_legacy_question_access():
            counts = footer_counts.read_counts(self.doc,
                                                questions=len(registration.read_open_items(self.outstanding())))
            sources = footer_counts.sources(self.doc)
        self.assertEqual(counts.questions, 1)
        self.assertEqual(footer_counts.counts_line(counts), "Review: 1 question")
        for record in self.issues.glob("*.md"):
            self.assertIn(record, sources)


    @legacy_question_store()
    def test_showrunner_footer_reads_migrated_records_without_the_legacy_list(self) -> None:
        self.file_question()
        self.migrate()
        production = showrunner_footer.Production("example", self.doc, "America/Los_Angeles",
                                                  showrunners.owner_for("example"))
        with self.forbid_legacy_question_access():
            self.assertEqual(showrunner_footer.open_questions([production]), 1)

    @legacy_question_store()
    def test_rename_state_keeps_a_migrated_question_and_its_fixed_asker(self) -> None:
        self.file_question()
        self.migrate()
        before = {path: path.read_bytes() for path in self.issues.glob("*.md")}
        row = staff.by_id(self.asker_id)
        assert row is not None
        removed = self.root / "removed-asker-worktree"
        self.assertFalse(removed.exists())
        row = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), removed),
                                 expected=row.worktree)
        displays = RenameDisplays(row, live=False)
        # A real send starts a detached delivery that writes under the fixture home after the test ends.
        with (self.forbid_legacy_question_access(), displays.installed(), redirect_stdout(io.StringIO()),
              mock.patch.object(shutdown, "rename_send_notice") as notice):
            _ = shutdown.rename_apply(str(self.asker_id), "renamed")
            renamed = staff.by_id(self.asker_id)
            assert renamed is not None
            self.assertEqual((renamed.id, renamed.name), (self.asker_id, "renamed"))
            _ = shutdown.rename_apply(str(self.asker_id), "renamed")
        notice.assert_called_once()
        self.assertEqual({path: path.read_bytes() for path in self.issues.glob("*.md")}, before)
        self.assertEqual(self.question_rows()[0]["asked_by"], self.asker_id)

    @legacy_question_store()
    def test_tidy_removes_only_the_wrapped_productions_open_questions(self) -> None:
        self.file_question()
        self.migrate()
        proposal = self.issues / "Keep this proposal.md"
        _ = proposal.write_text("---\nstatus: open\ntags: [proposal]\n---\nKeep this proposal.\n")
        before = proposal.read_bytes()
        _ = self.doc.write_text(self.doc.read_text() + "\n> **Status: PRODUCTION — wrapped.** Complete.\n")
        shutil.rmtree(self.state / f"notifier/showrunner-{self.fixture_staff_id()}")
        with (self.forbid_legacy_question_access(),
              mock.patch.object(tidy_wrapped, "STATE_DIR", self.state / "showrunner"),
              mock.patch.object(tidy_wrapped, "NOTIFIER_STATE_DIR", self.state / "notifier"),
              redirect_stdout(io.StringIO())):
            result = tidy_wrapped.main([str(self.doc)])
        self.assertEqual(result, 0)
        self.assertEqual(self.question_rows(), [])
        self.assertEqual(proposal.read_bytes(), before)

    def test_migration_rerun_completes_after_the_record_write(self) -> None:
        legacy = {"since": "2026-10-06T08:00", "text": "Choose the layout",
                  "question": "Keep the layout?", "asked_by": "alpha",
                  "review_unavailable": "offline", "after": "2099-01-02T08:00"}
        _ = self.outstanding().write_text(json.dumps([legacy]))
        original = self.outstanding().read_bytes()
        replace = os.replace

        def stop_after_record(source: Path, destination: Path) -> None:
            if Path(destination) == self.outstanding():
                self.assertEqual(len(self.question_rows()), 1)
                raise KeyboardInterrupt("Stop before the legacy list removal")
            replace(source, destination)

        with mock.patch.object(os, "replace", side_effect=stop_after_record), self.assertRaises(KeyboardInterrupt):
            _ = self.run_command("migrate-questions")
        self.assertEqual(self.outstanding().read_bytes(), original)
        self.migrate()
        rows = self.question_rows()
        self.assertEqual(rows, [{**legacy, "asked_by": self.asker_id, "review_id": "Q1"}])
        remaining: object = cast(object, json.loads(self.outstanding().read_text())) if self.outstanding().exists() else []
        self.assertEqual(remaining, [])
        before = self.store_snapshot()
        self.migrate()
        self.assertEqual(self.store_snapshot(), before)

    def test_interrupted_migration_keeps_unwritten_questions_during_ordinary_writes(self) -> None:
        for action in ("answer", "questions"):
            with self.subTest(action=action):
                for path in self.issues.glob("*.md"):
                    path.unlink()
                legacy = [{"since": "2026-10-06T08:00", "text": title,
                           "question": title + "?", "asked_by": str(self.asker_id)}
                          for title in ("Choose the layout", "Choose the compiler")]
                _ = self.outstanding().write_text(json.dumps(legacy))
                replace = os.replace
                written: list[Path] = []

                def stop_after_first_record(source: Path, destination: Path) -> None:
                    target = Path(destination)
                    if target.suffix == ".md" and target.parent == self.issues:
                        if written:
                            raise KeyboardInterrupt("Stop after the first question record")
                        written.append(target)
                    replace(source, destination)

                with (mock.patch.object(os, "replace", side_effect=stop_after_first_record),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = self.run_command("migrate-questions")
                self.assertEqual(len(written), 1)
                if action == "answer":
                    result = self.run_command("answer", "--item", "Choose the layout")
                    expected = ["Choose the compiler"]
                else:
                    state = self.question_state(["Choose the layout"])
                    result = self.run_command("questions", "--state", str(state))
                    expected = ["Choose the layout", "Choose the compiler"]
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.migrate()
                self.assertCountEqual([row["text"] for row in self.question_rows()], expected)

    def test_migration_keeps_identical_question_text_from_distinct_askers(self) -> None:
        owner = staff.by_id(self.asker_id)
        assert owner is not None
        second = fixture_member("unit", name="beta", parent=owner.parent,
                                worktree=staff.PresentWorktree(remote.local_machine(), self.root / "beta"))
        legacy = [{"since": "2026-10-06T08:00", "text": "Choose the layout",
                   "question": "Keep the layout?", "asked_by": str(asker)}
                  for asker in (self.asker_id, second.id)]
        _ = self.outstanding().write_text(json.dumps(legacy))
        self.migrate()
        rows = self.question_rows()
        self.assertEqual(len(rows), 2)
        self.assertCountEqual([row["asked_by"] for row in rows], [self.asker_id, second.id])
        before = self.store_snapshot()
        self.migrate()
        self.assertEqual(self.store_snapshot(), before)

    def test_next_keeps_local_items_when_a_remote_child_has_a_local_reminder(self) -> None:
        self.write_open_for("example", {"since": "2026-10-06T08:00", "text": "Choose the layout", "question": "Choose the layout?"})
        parent = staff.by_id(self.asker_id)
        assert parent is not None
        child = fixture_member("showrunner", name="remote-child", parent=parent.parent,
                               doc=staff.LiveDoc("macbook", self.doc.with_name("remote-child-production.md")))
        reminder = self.outstanding().with_name("remote-child.json")
        _ = reminder.write_text(json.dumps([{"since": "2026-10-06T08:00", "text": "Choose the compiler"}]))
        before = reminder.read_bytes()
        errors = io.StringIO()
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            identities = registration.QuestionStaff.read()
            self.assertIn(child.name, identities.names("example", below=True))
            self.assertNotIn(child.name, identities.documents())
            owner = identities.owner(self.doc)
            with redirect_stderr(errors):
                queue = next_item.read_queue("question", self.doc, below=True, record=identities.record)
        self.assertEqual([entry.key for entry in queue.entries], [f"{owner.id}: Choose the layout"])
        self.assertEqual(errors.getvalue().splitlines(), ["questions: remote-child: ownership evidence is unavailable"])
        self.assertEqual(reminder.read_bytes(), before)

    def test_descendant_without_a_timer_remains_in_next_and_answer_search(self) -> None:
        child_doc = self.document_for("child")
        parent = staff.by_id(self.asker_id)
        assert parent is not None
        child = fixture_member("showrunner", name="child", parent=parent.parent,
                               doc=staff.LiveDoc(remote.local_machine(), child_doc))
        self.write_open_for("child", {"since": "2026-10-06T08:00", "text": "Choose the compiler",
                                      "question": "Use this compiler?", "asked_by": str(child.id)})
        self.assertFalse((self.state / "notifier/showrunner-child").exists())
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            queue = next_item.read_queue("question", self.doc, below=True)
        self.assertEqual([entry.key for entry in queue.entries], [f"{child.id}: Choose the compiler"])
        answer = self.run_command("answer", "--item", "Choose the compiler")
        self.assertEqual(answer.returncode, 0, answer.stdout + answer.stderr)
        self.assertIn("child: Choose the compiler", answer.stdout)
        self.assertEqual(self.question_rows(), [])

    def test_questions_table_uses_one_staff_snapshot_without_an_explicit_document(self) -> None:
        self.file_question()
        from scripts.production.cli_fixture import invoke_cli
        owner = staff.by_id(self.fixture_staff_id())
        assert owner is not None
        environment = {**self.env, "CLAUDE_CODE_SESSION_ID": owner.current_session, "CODEX_THREAD_ID": ""}
        with (mock.patch.object(staff, "snapshot", wraps=staff.snapshot) as snapshot,
              mock.patch.object(session_staff, "member_sources",
                                wraps=session_staff.member_sources) as sources):
            result = invoke_cli(registration, registration.main, ["questions-table"],
                                environment, self.checkout, production_state=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Choose the layout", result.stdout)
        snapshot.assert_called_once_with()
        self.assertEqual(sources.call_count, 1)

    def test_footer_ignores_questions_when_the_document_has_no_local_staff_owner(self) -> None:
        self.file_question()
        owner = staff.by_id(self.asker_id)
        assert owner is not None and isinstance(owner.parent, staff.ReportsTo)
        parent = owner.parent.id
        record = staff.snapshot()
        rows = tuple(replace(row, doc=staff.LiveDoc("macbook", self.doc)) if row.id == parent else row
                     for row in record.rows)
        with staff.supplied_snapshot(replace(record, rows=rows)):
            with mock.patch.dict(os.environ, self.env), production_paths(self.env):
                production = showrunner_footer.Production("example", self.doc, "America/Los_Angeles",
                                                      showrunners.owner_for("example"))
                errors = io.StringIO()
                with redirect_stderr(errors):
                    self.assertEqual(showrunner_footer.open_questions([production]), 0)
                self.assertIn("questions: unavailable", errors.getvalue())
                self.assertEqual(registration.read_open_items(self.outstanding()), [])
                self.assertIn(self.doc, footer_counts.sources(self.doc))
            refused = self.run_command("ask", "--text", "Choose the compiler", "--ask", "Use it?")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("no showrunner staff row", refused.stdout + refused.stderr)

    def store_snapshot(self) -> dict[str, tuple[bytes, int]]:
        paths = [*self.issues.rglob("*.md"), *self.outstanding().parent.glob("*.json"),
                 *self.outstanding().parent.glob("*.jsonl")]
        return {str(path.relative_to(self.root)): (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}

    def test_answer_resolves_the_fixed_asker_after_a_rename(self) -> None:
        self.file_question()
        _ = staff.rename(self.asker_id, "renamed")
        references: list[str] = []
        resolve = staff.StaffSnapshot.by_member_reference

        def resolve_reference(record: staff.StaffSnapshot, reference: str) -> staff.StaffRow | None:
            references.append(reference)
            return resolve(record, reference)

        with mock.patch.object(staff.StaffSnapshot, "by_member_reference", resolve_reference):
            result = self.run_command("answer", "--item", "Choose the layout")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(self.asker_id), references)
        self.assertIn("renamed", result.stdout)
        self.assertNotIn("relay: to alpha", result.stdout)

        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            production = read_production("example")
            identities = registration.QuestionStaff.read()
            asker = registration.StaffAsker(self.asker_id)
            relay = registration.answer_relay(production, production.name, asker, identities)
            self.assertEqual(relay.recipient, self.asker_id)
            self.assertEqual(relay.line, registration.relay_line(production, production.name, asker, identities))
            with self.assertRaises(registration.RegistrationFailure):
                _ = registration.answer(production, "Choose the layout", identities=identities, only_open=True)

    def test_answer_resolves_the_fixed_asker_after_a_transfer(self) -> None:
        self.file_question()
        destination = fixture_member("showrunner", name="destination")
        _ = staff.move(self.asker_id, staff.ReportsTo(destination.id))
        references: list[str] = []
        resolve = staff.StaffSnapshot.by_member_reference

        def resolve_reference(record: staff.StaffSnapshot, reference: str) -> staff.StaffRow | None:
            references.append(reference)
            return resolve(record, reference)

        with mock.patch.object(staff.StaffSnapshot, "by_member_reference", resolve_reference):
            result = self.run_command("answer", "--item", "Choose the layout")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(self.asker_id), references)
        self.assertIn("destination", result.stdout)
        self.assertIn("alpha", result.stdout)

    def test_followup_waits_for_the_reply_and_keeps_the_exchange(self) -> None:
        self.file_question()
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            production = read_production("example")
            relay = registration.followup(production, "Choose the layout", "Which file holds it?")
            self.assertEqual(relay.recipient, self.asker_id)
            pending, = registration.question_records(production, registration.QuestionStaff.read())
            assert "followup" in pending.item
            self.assertEqual(pending.item["followup"].get("recipient"), relay.recipient)
            with self.assertRaises(registration.RegistrationFailure):
                _ = registration.followup(production, "Choose the layout", "A second one")
        waiting = self.run_command("open")
        self.assertEqual(waiting.returncode, 0, waiting.stdout + waiting.stderr)
        self.assertIn("waiting for the asker's reply since", waiting.stdout)
        self.assertIn("0 due, 0 deferred, 1 waiting for a reply", waiting.stdout)
        self.assertNotIn("Keep the layout?", self.run_command("next").stdout)

        # List 2495: a failed reply saves at the first call, in the reader's simple form.
        words = "Use the layout settings."
        with mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(self.state / "notify")}):
            with rewriting_reader(words):
                replied = self.run_command("reply", "--item", "Choose the layout", "--text", "Use /tmp/layout.toml.")
                # A repeat with the same original words is a success with no second save.
                repeated = self.run_command("reply", "--item", "Choose the layout", "--text", "Use /tmp/layout.toml.")
        self.assertEqual(replied.returncode, 0, replied.stdout + replied.stderr)
        self.assertIn("reply: ok", replied.stdout)
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        again = self.run_command("reply", "--item", "Choose the layout", "--text", "Again")
        self.assertNotEqual(again.returncode, 0)
        listed = self.run_command("open")
        self.assertIn("1 due, 0 deferred", listed.stdout)
        self.assertIn(f"Follow-up: Which file holds it?\nReply: {words}", listed.stdout)
        row = self.question_rows()[-1]
        self.assertEqual(row.get("followups"),
                         [{"followup": "Which file holds it?", "reply": words, "replied_at": row["answered_at"]}])

    def test_reply_reviews_without_record_locks_and_refuses_a_closed_question(self) -> None:
        self.file_question()
        words = "Use the layout settings."
        other_reply = "Use the existing settings."
        question = self.question_record_path("Choose the layout")
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            scope = read_production("example")
            _ = registration.followup(scope, "Choose the layout", "Where is the setting?")
            owner_lock = self.outstanding().with_suffix(".lock")
            number_lock = owner_lock.parent.parent / "review-folders" / scope.owner.id / "question-numbers.lock"

            def read_draft(*_args: object, **_kwargs: object) -> review.QuestionAccepted:
                for path in (owner_lock, number_lock):
                    with path.open("r") as handle:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(registration.RegistrationFailure, "while nate waits for a follow-up answer"):
                    registration.withdraw(scope, "Choose the layout")
                with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted(other_reply)):
                    registration.reply(scope, "Choose the layout", other_reply)
                registration.withdraw(scope, "Choose the layout")
                return review.QuestionAccepted(words)

            with mock.patch.object(review, "review_question", side_effect=read_draft) as reader:
                with self.assertRaisesRegex(registration.RegistrationFailure, "no longer open"):
                    registration.reply(scope, "Choose the layout", words)
            reader.assert_called_once()
        self.assertEqual(self.question_rows(), [])
        self.assertNotIn(words, question.read_text())
        self.assertIn(other_reply, question.read_text())

    @legacy_question_store()
    def test_selected_reply_refuses_an_unreadable_question_before_and_after_review(self) -> None:
        self.file_question()
        title = "Choose the layout"
        answer = "Use the layout settings."
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            scope = read_production("example")
            _ = registration.followup(scope, title, "Where is the setting?")
            identities = registration.QuestionStaff.read()
            selected, = registration.question_records(scope, identities)
            path = selected.path
            saved = path.read_bytes()
            registration_line = next(line for line in saved.splitlines() if line.startswith(b"registration: "))
            cases = (
                (b"---\n\xff\n", OSError, "Cannot read record"),
                (saved.replace(registration_line, b"registration: {}", 1),
                 registration.RegistrationFailure, "invalid question registration"),
            )
            for broken, error, reason in cases:
                with (self.subTest(reason=reason),
                      mock.patch.object(review, "review_question",
                                        return_value=review.QuestionAccepted(answer)) as reader):
                    _ = path.write_bytes(broken)
                    with self.assertRaisesRegex(error, reason) as refusal:
                        _ = registration.prepare_reply_record(selected, answer, "alpha", identities=identities)
                    self.assertIn(str(path), str(refusal.exception))
                    self.assertEqual(path.read_bytes(), broken)
                    reader.assert_not_called()

                    _ = path.write_bytes(saved)
                    save = registration.prepare_reply_record(selected, answer, "alpha", identities=identities)
                    _ = path.write_bytes(broken)
                    with self.assertRaisesRegex(error, reason) as refusal:
                        save()
                    self.assertIn(str(path), str(refusal.exception))
                    self.assertEqual(path.read_bytes(), broken)
                    reader.assert_called_once()

    def test_reply_saves_the_words_when_the_reader_gives_no_rewrite(self) -> None:
        """List 2495: a model refusal with no rewrite saves the words as given, at the first call."""
        self.file_question()
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            _ = registration.followup(read_production("example"), "Choose the layout", "Where is the setting?")
        first = "Use the layout settings."
        with mock.patch.object(review, "review_question",
                               return_value=review.QuestionReviewFailed(first, ("Name the panel.",))):
            saved = self.run_command("reply", "--item", "Choose the layout", "--text", first)
        self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
        exchanges = cast(list[registration.FollowupExchange], self.question_rows()[-1]["followups"])
        self.assertEqual(exchanges[-1]["reply"], first)

    def test_reply_saves_the_reason_when_the_console_reviewer_times_out(self) -> None:
        self.file_question()
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            _ = registration.followup(read_production("example"), "Choose the layout", "Where is the setting?")
        words = "Use the layout settings."
        with mock.patch.object(review, "review_question",
                               return_value=review.QuestionReviewUnavailable(words, "timeout")):
            replied = self.run_command("reply", "--item", "Choose the layout", "--text", words)

        self.assertEqual(replied.returncode, 0, replied.stdout + replied.stderr)
        row, = self.question_rows()
        self.assertNotIn("review_unavailable", row)
        self.assertEqual(row["followups"], [
            {"followup": "Where is the setting?", "reply": words, "review_unavailable": "timeout", "replied_at": row["answered_at"]},
        ])
        opened = self.run_command("open")
        self.assertEqual(opened.returncode, 0, opened.stdout + opened.stderr)
        self.assertIn("1 due, 0 deferred", opened.stdout)
        self.assertIn(f"Reply: {words}", opened.stdout)

    def test_reminder_replacement_and_answer_preserve_the_filed_question(self) -> None:
        self.file_question()
        state = self.question_state(["Review the release notes"])
        with mock.patch.object(review, "review_question", side_effect=AssertionError("A reminder needs no review")):
            result = self.run_command("questions", "--state", str(state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        listed = self.run_command("open")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertIn("Review the release notes", listed.stdout)
        self.assertIn("Keep the layout?", listed.stdout)
        self.assertIn("2 due, 0 deferred", listed.stdout)

        answered = self.run_command("answer", "--item", "Review the release notes")
        self.assertEqual(answered.returncode, 0, answered.stdout + answered.stderr)
        self.assertEqual(answered.stdout.splitlines(),
                         ["relay: none; the item belongs to this production",
                          "answer: ok — example: Review the release notes"])
        remaining = self.run_command("next")
        self.assertIn("Keep the layout?", remaining.stdout)
        self.assertNotIn("Review the release notes", remaining.stdout)

    def test_next_keeps_the_shown_question_until_its_answer(self) -> None:
        self.file_question()
        first = self.run_command("next")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("Keep the layout?", first.stdout)
        with mock.patch.object(review, "review_question", return_value=review.QuestionAccepted("Ship the release?")):
            filed = self.run_command("ask", "--text", "Choose the release", "--ask", "Ship the release?",
                                     "--unit", "alpha", "--urgency", "user")
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        repeated = self.run_command("next")
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(repeated.stdout.splitlines()[0], first.stdout.splitlines()[0])
        self.assertIn("1 more due", repeated.stdout)
        answered = self.run_command("answer", "--item", "Choose the layout")
        self.assertEqual(answered.returncode, 0, answered.stdout + answered.stderr)
        following = self.run_command("next")
        self.assertEqual(following.returncode, 0, following.stdout + following.stderr)
        self.assertIn("Ship the release?", following.stdout)
        self.assertNotIn("Keep the layout?", following.stdout)

    def test_question_table_lists_a_filed_question_beside_an_excluded_proposal(self) -> None:
        proposal = self.issues / "A separate proposal.md"
        _ = proposal.write_text("\n".join([
            "---", "status: open", "tags: [issue, proposal]", "proposal_id: P1",
            "proposed_by: example", "date_created: 2026-11-02", "---", "A separate proposal.", "",
        ]), encoding="utf-8")
        proposal_before = proposal.read_bytes()
        self.file_question()
        records = [self.question_record_path("Choose the layout")]
        self.assertEqual(len(records), 1)
        stored = records[0].read_text(encoding="utf-8")
        self.assertIn(str(self.asker_id), stored)
        self.assertIn("Keep the layout?", stored)
        listed = self.run_command("questions-table")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertIn("|", listed.stdout)
        self.assertIn("Choose the layout", listed.stdout)
        self.assertIn("alpha", listed.stdout)
        self.assertNotIn("A separate proposal", listed.stdout)
        answered = self.run_command("answer", "--item", "Choose the layout")
        self.assertEqual(answered.returncode, 0, answered.stdout + answered.stderr)
        closed = self.run_command("questions-table")
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.assertNotIn("Choose the layout", closed.stdout)
        self.assertEqual(proposal.read_bytes(), proposal_before)

    def test_question_store_migration_is_idempotent_and_preserves_next(self) -> None:
        _ = self.outstanding().write_text(json.dumps([{"since": "2026-10-06T08:00", "text": "Choose the layout",
                                        "question": "Keep the layout?", "reviewed": "Keep the layout?",
                                        "asked_by": "alpha"}]))
        migrated = self.run_command("migrate-questions")
        self.assertEqual(migrated.returncode, 0, migrated.stdout + migrated.stderr)
        rows = self.question_rows()
        self.assertEqual(rows[0]["asked_by"], self.asker_id)
        remaining: object = cast(object, json.loads(self.outstanding().read_text())) if self.outstanding().exists() else []
        self.assertEqual(remaining, [])
        records = list(self.issues.glob("*.md"))
        self.assertEqual(len(records), 1)
        self.assertIn(str(self.asker_id), records[0].read_text(encoding="utf-8"))
        following = self.run_command("next")
        self.assertEqual(following.returncode, 0, following.stdout + following.stderr)
        self.assertEqual(following.stdout.splitlines(),
                         ["example, since Tue Oct 06 08:00, asked by alpha: Keep the layout?",
                          "next: ok — 0 more due"])
        before = self.store_snapshot()
        repeated = self.run_command("migrate-questions")
        self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
        self.assertEqual(self.store_snapshot(), before)

    def test_native_next_releases_a_question_in_the_repeated_dst_hour(self) -> None:
        self.file_question()
        state = self.question_state([{"text": "Choose the layout", "after": "2026-11-01T01:45"}])
        deferred = self.run_command("questions", "--state", str(state))
        self.assertEqual(deferred.returncode, 0, deferred.stdout + deferred.stderr)
        zone = ZoneInfo("America/Los_Angeles")
        for fold, next_text, table_state in (
                (0, "no question is open", "deferred until 2026-11-01T01:45"),
                (1, "Keep the layout?", "waiting for your answer")):
            now = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=fold)
            clock = mock.Mock(wraps=datetime, now=mock.Mock(return_value=now))
            with self.subTest(fold=fold), mock.patch.object(registration, "datetime", clock):
                following = self.run_command("next")
                self.assertEqual(following.returncode, 0, following.stdout + following.stderr)
                self.assertIn(next_text, following.stdout)
                table = self.run_command("questions-table")
                self.assertEqual(table.returncode, 0, table.stdout + table.stderr)
                self.assertIn(table_state, table.stdout)

    def test_ask_holds_a_fast_failure_with_the_model_findings_before_publication(self) -> None:
        title = "Keep the layout?"
        context = "Your layout settings are in /tmp/layout.toml."
        notify = self.state / "notify"
        key = review.QuestionKey(self.fixture_owner_name(), title)
        with mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(notify)}):
            with mock.patch.object(review, "review_question",
                                   return_value=review.QuestionReviewFailed(
                                       title + "\n\n" + context, ("Name the screen.",))) as reviewer:
                result = self.run_command("ask", "--ask", title, "--context", context, "--unit", "alpha")
            reviewer.assert_called_once_with(key, title + "\n\n" + context, console_kind="question")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("question held for review: Keep the layout?: ", result.stdout)
            self.assertIn("omit-file-path: /tmp/layout.toml", result.stdout)
            self.assertIn("Name the screen.", result.stdout)
            self.assertEqual(list(self.issues.glob("*.md")), [])
            hold = notify / "questions" / f"{key.digest}.json"
            self.assertEqual(json.loads(hold.read_text()), {
                "slug": key.name, "text": title, "question": title + "\n\n" + context,
                "details": ["Name the screen.", "omit-file-path: /tmp/layout.toml"],
            })

            revised = "The new layout uses more space on your screen."
            with mock.patch.object(review, "review_question") as reviewer:
                filed = self.run_command("ask", "--ask", title, "--context", revised, "--unit", "alpha")
            self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
            reviewer.assert_not_called()
            self.assertEqual(len(self.question_rows()), 1)

    def test_ask_path_hold_shows_the_command_hint_after_the_reason(self) -> None:
        title = "Update the Mac?"
        context = "On the Mac, type git -C ~/nixos pull in a terminal, then type rebuild."
        notify = self.state / "notify"
        with (mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(notify)}),
              mock.patch.object(review, "review_question") as reviewer):
            result = self.run_command("ask", "--ask", title, "--context", context, "--unit", "alpha")
        reviewer.assert_called_once()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        reason = f"question held for review: {title}: omit-file-path: ~/nixos."
        hint = "Put any path that Nate must type in the backticked command after `Run this command:`."
        self.assertIn(f"{reason} {hint}", result.stdout)
        key = review.QuestionKey(self.fixture_owner_name(), title)
        hold = notify / "questions" / f"{key.digest}.json"
        self.assertEqual(json.loads(hold.read_text()), {
            "slug": key.name, "text": title, "question": title + "\n\n" + context,
            "details": ["omit-file-path: ~/nixos"],
        })

        revised = f"{title}\n\nRun this command: `git -C ~/nixos pull`\n\nThen type rebuild on the Mac."
        runner = ConsoleEditingReviewer((
            {"title": title, "text": revised},
            {"verdict": "send", "title": "", "action": None, "body": revised, "questions": [],
             "failed_rules": [], "preserves_original": True},
        ))
        with (mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(notify)}),
              mock.patch.object(review, "review_question") as reviewer,
              mock.patch.object(review, "GUIDE", self.root),
              mock.patch.object(review, "reviewer_environment", return_value=({}, "claude2")),
              mock.patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(Path("claude"))),
              mock.patch.object(review, "run_process", new=runner)):
            result = self.run_command("ask", "--ask", title, "--context", context, "--unit", "alpha")
        reviewer.assert_not_called()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(len(runner.prompts), 2, result.stdout + result.stderr)
        finding = result.stdout.index(f"{reason} {hint}")
        rewrite = result.stdout.index("The Console check rewrote the draft.")
        checked_command = result.stdout.index("Run this command: `git -C ~/nixos pull`")
        resend = result.stdout.index("Send this text again as written")
        self.assertLess(finding, rewrite)
        self.assertLess(rewrite, checked_command)
        self.assertLess(checked_command, resend)
        self.assertEqual(result.stdout.count("omit-file-path: ~/nixos"), 1)

        _, _, after_heading = result.stdout.partition("The Console check rewrote the draft.\n\n")
        printed, _, _ = after_heading.partition("\n\nSend this text again as written")
        self.assertEqual(printed, revised)
        copied_title, _, copied_context = printed.partition("\n\n")
        with (mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(notify)}),
              mock.patch.object(review, "review_question", side_effect=AssertionError("The resend uses the approval"))
              as reviewer):
            filed = self.run_command("ask", "--ask", copied_title, "--context", copied_context, "--unit", "alpha")
        reviewer.assert_not_called()
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        self.assertEqual([row["question"] for row in self.question_rows()], [printed])

    def test_ask_does_not_offer_a_rewrite_with_a_new_title(self) -> None:
        title, body = "Keep the layout?", "The panel uses phase 4."
        new_title = "Keep the panel?"
        runner = ConsoleEditingReviewer((
            {"verdict": "rewrite", "title": "", "action": None, "body": f"{title}\n\n{body}", "questions": [],
             "failed_rules": [{"rule": "console-standard-5", "quote": "phase 4"}]},
            {"title": new_title, "text": f"{new_title}\n\nThe panel is ready."},
        ))
        with (mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(self.state / "notify")}),
              using_console_reviewer(runner, self.root)):
            held = self.run_command("ask", "--ask", title, "--context", body, "--unit", "alpha")
        self.assertEqual(held.returncode, 2, held.stdout + held.stderr)
        self.assertIn("console-standard-5: phase 4", held.stdout)
        self.assertNotIn("The Console check rewrote the draft.", held.stdout)
        self.assertEqual(self.question_rows(), [])
        self.assertEqual(len(runner.prompts), 2)

    def test_questions_resend_uses_the_prepared_title_and_body(self) -> None:
        notify = self.state / "notify"
        body = "The panel opens.\n\nBoth labels fit."

        def run(key: review.QuestionKey, text: str, *, console_kind: str) -> review.QuestionOutcome:
            return real_review_question(key, text, runner=runner, console_kind=console_kind)

        for title, revised_title, indent in (("Open the panel?", "Open the panel?", "    "),
                                             ("Open the settings?", "Keep the labels?", "")):
            full_rewrite = f"## {revised_title}\n\n{body}"
            accepted: dict[str, object] = {"verdict": "send", "title": "", "action": None,
                                           "questions": [], "failed_rules": []}
            draft = "Open /tmp/layout.toml. Both labels fit."
            runner = ConsoleEditingReviewer((
                {**accepted, "body": f"## {title}\n\n{draft}"},
                {"title": revised_title, "text": body},
                {**accepted, "body": full_rewrite, "preserves_original": True},
            ))
            with (self.subTest(indent=indent), mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(notify)}),
                  mock.patch.object(review, "review_question", new=run),
                  mock.patch.object(review, "GUIDE", self.root),
                  mock.patch.object(review, "reviewer_environment", return_value=({}, "claude2")),
                  mock.patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(Path("claude"))),
                  mock.patch.object(review, "run_process", new=runner)):
                state = self.question_state([{"text": title, "question": draft}])
                held = self.run_command("questions", "--state", str(state))
                self.assertEqual(held.returncode, 2, held.stdout + held.stderr)
                self.assertEqual(len(runner.prompts), 3)
                report, _, after_heading = held.stdout.partition("\n\nThe Console check rewrote the draft.\n\n")
                self.assertIn("omit-file-path: /tmp/layout.toml", report)
                self.assertEqual(len(report.splitlines()), 1)
                printed, _, _ = after_heading.partition("\n\nSend this text again as written")
                self.assertEqual(printed, full_rewrite)
                heading, _, copied_body = printed.partition("\n\n")
                copied_title = heading.removeprefix("## ")
                state = self.question_state([{"text": copied_title, "question": indent + copied_body}])
                filed = self.run_command("questions", "--state", str(state))
                self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
                self.assertEqual(len(runner.prompts), 3)
                self.assertIn(indent + copied_body, [row["question"] for row in self.question_rows()])

    def test_questions_holds_rewrites_with_occupied_titles(self) -> None:
        question_title = "Choose the layout"
        reminder_title = "Review the labels"
        legacy_title = "Keep the panel"
        self.file_question(question_title, "Keep the current layout?")
        seeded = self.run_command("questions", "--state", str(self.question_state([reminder_title])))
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        rows = self.question_rows()
        outstanding = self.outstanding()
        saved = cast(list[dict[str, str]], json.loads(outstanding.read_text(encoding="utf-8")))
        saved.append({"since": "2026-10-06T08:00", "text": legacy_title, "question": "Keep the old panel?"})
        _ = outstanding.write_text(json.dumps(saved), encoding="utf-8")
        before = outstanding.read_bytes()
        body = "Both labels fit."

        cases: tuple[tuple[str, list[str]], ...] = (
            (question_title, []), (reminder_title, []), (f" {legacy_title}", []), ("Check the panel", ["Check the panel"]))
        for number, (title, siblings) in enumerate(cases):
            notify = self.state / f"notify-{number}"
            runner = ConsoleEditingReviewer(({"title": title, "text": body},))
            with (self.subTest(title=title), mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(notify)}),
                  mock.patch.object(review, "review_question") as reader,
                  mock.patch.object(review, "GUIDE", self.root),
                  mock.patch.object(review, "reviewer_environment", return_value=({}, "claude2")),
                  mock.patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(Path("claude"))),
                  mock.patch.object(review, "run_process", new=runner)):
                state = self.question_state([{"text": "Open the panel", "question": "Read /tmp/layout.toml."}, *siblings])
                held = self.run_command("questions", "--state", str(state))
                self.assertEqual(held.returncode, 2, held.stdout + held.stderr)
                self.assertIn("omit-file-path: /tmp/layout.toml", held.stdout)
                self.assertNotIn("The Console check rewrote the draft.", held.stdout)
                self.assertEqual(len(runner.prompts), 1)
                reader.assert_called_once()
                self.assertEqual(self.question_rows(), rows)
                self.assertEqual(outstanding.read_bytes(), before)
                self.assertFalse(list((notify / "question-verdicts").glob("*.json")))

    def test_questions_reuses_the_title_of_a_closed_legacy_question(self) -> None:
        title = "Check the panel"
        old_body = "Keep the old panel?"
        self.file_question(title, old_body)
        legacy = self.question_rows()[0]
        closed = self.run_command("answer", "--item", title)
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.assertEqual(self.question_rows(), [])
        outstanding = self.outstanding()
        _ = outstanding.write_text(json.dumps([legacy]), encoding="utf-8")
        before = outstanding.read_bytes()
        body = "Both labels fit."
        full_rewrite = f"## {title}\n\n{body}"
        runner = ConsoleEditingReviewer((
            {"title": title, "text": body},
            {"verdict": "send", "title": "", "action": None, "body": full_rewrite,
             "questions": [], "failed_rules": [], "preserves_original": True},
        ))
        initial = self.question_state([{"text": "Open the panel", "question": "Read /tmp/layout.toml. Both labels fit."}])
        with (mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(self.state / "notify")}),
              mock.patch.object(review, "review_question") as reader,
              mock.patch.object(review, "GUIDE", self.root),
              mock.patch.object(review, "reviewer_environment", return_value=({}, "claude2")),
              mock.patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(Path("claude"))),
              mock.patch.object(review, "run_process", new=runner)):
            held = self.run_command("questions", "--state", str(initial))
            self.assertEqual(held.returncode, 2, held.stdout + held.stderr)
            self.assertIn(full_rewrite, held.stdout)
            self.assertEqual(outstanding.read_bytes(), before)
            reader.assert_called_once()
            retry = self.question_state([{"text": title, "question": body}])
            filed = self.run_command("questions", "--state", str(retry))
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        self.assertEqual([(row["text"], row["question"]) for row in self.question_rows()], [(title, body)])
        self.assertEqual(json.loads(outstanding.read_text(encoding="utf-8")), [])
        self.assertEqual(len(runner.prompts), 2)
        reader.assert_called_once()

    def test_questions_reviews_a_submitted_legacy_body_before_filing(self) -> None:
        title, body = "Choose the layout", "Keep the layout?"
        outstanding = self.outstanding()
        legacy = {"since": "2026-10-06T08:00", "text": title, "question": body}
        _ = outstanding.write_text(json.dumps([legacy]), encoding="utf-8")
        before = outstanding.read_bytes()
        state = self.question_state([{"text": title, "question": body}, "Review the labels"])
        with mock.patch.object(review, "review_question", return_value=review.QuestionAwaitingFacts(
                body, ("Which layout?",))) as reader:
            held = self.run_command("questions", "--state", str(state))
        reader.assert_called_once()
        self.assertEqual(held.returncode, 2, held.stdout + held.stderr)
        self.assertIn("Which layout?", held.stdout)
        self.assertEqual(outstanding.read_bytes(), before)
        self.assertEqual(self.question_rows(), [])

        with mock.patch.object(review, "review_question") as reader:
            filed = self.run_command("questions", "--state", str(state))
        reader.assert_not_called()
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        row, = self.question_rows()
        self.assertEqual((row["text"], row["question"], row["reviewed"]), (title, body, body))

    def test_questions_keeps_the_existing_question_and_reminder_fields(self) -> None:
        title, body = "Choose the layout", "Keep the current layout?"
        reminder = "Review the labels"
        self.file_question(title, body)
        seeded = self.run_command("questions", "--state", str(self.question_state([reminder])))
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        rows, reminders = self.question_rows(), self.outstanding().read_bytes()
        state = self.question_state([{"text": title, "question": "Remove the layout?"},
                                     {"text": reminder, "question": body}])
        with mock.patch.object(review, "review_question") as reader:
            saved = self.run_command("questions", "--state", str(state))
        reader.assert_not_called()
        self.assertEqual(saved.returncode, 0, saved.stdout + saved.stderr)
        self.assertEqual(self.question_rows(), rows)
        self.assertEqual(self.outstanding().read_bytes(), reminders)

    def test_questions_reserves_the_titles_of_approved_rewrites(self) -> None:
        title = "Check the panel"
        body = "Both labels fit."
        runner = ConsoleEditingReviewer((
            {"title": title, "text": body},
            {"verdict": "send", "title": "", "action": None, "body": f"## {title}\n\n{body}",
             "questions": [], "failed_rules": [], "preserves_original": True},
            {"title": title, "text": "The left label fits."},
        ))
        state = self.question_state([
            {"text": "Check both labels", "question": "Read /tmp/labels.toml."},
            {"text": "Check one label", "question": "Read /tmp/label.toml."},
        ])
        with (mock.patch.dict(self.env, {"NOTIFY_STATE_DIR": str(self.state / "notify")}),
              mock.patch.object(review, "review_question") as reader,
              mock.patch.object(review, "GUIDE", self.root),
              mock.patch.object(review, "reviewer_environment", return_value=({}, "claude2")),
              mock.patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(Path("claude"))),
              mock.patch.object(review, "run_process", new=runner)):
            held = self.run_command("questions", "--state", str(state))
        self.assertEqual(held.returncode, 2, held.stdout + held.stderr)
        self.assertIn("omit-file-path: /tmp/label.toml", held.stdout)
        self.assertEqual(held.stdout.count("The Console check rewrote the draft."), 1)
        self.assertIn(f"## {title}\n\n{body}", held.stdout)
        self.assertNotIn("The left label fits.", held.stdout)
        self.assertEqual(len(runner.prompts), 3)
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(self.question_rows(), [])

    def test_question_review_and_defer_keep_the_fixed_asker(self) -> None:
        unavailable = review.QuestionReviewUnavailable("Keep the layout?", "fixture timeout")
        with mock.patch.object(review, "review_question", return_value=unavailable) as reviewer:
            filed = self.run_command("ask", "--text", "Choose the layout", "--ask", "Keep the layout?",
                                     "--unit", "alpha")
        reviewer.assert_called_once()
        self.assertEqual(filed.returncode, 0, filed.stdout + filed.stderr)
        state = self.question_state([{"text": "Choose the layout", "after": "2099-01-02T08:00"}])
        deferred = self.run_command("questions", "--state", str(state))
        self.assertEqual(deferred.returncode, 0, deferred.stdout + deferred.stderr)
        listed = self.run_command("open")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertIn("deferred until", listed.stdout)
        self.assertIn("Keep the layout?", listed.stdout)
        self.assertIn("0 due, 1 deferred", listed.stdout)
        rows = self.question_rows()
        self.assertEqual(rows[0]["asked_by"], self.asker_id)
        self.assertEqual(rows[0]["review_unavailable"], "fixture timeout")

    def test_open_and_answer_use_the_document_owner_without_a_timer_after_rename(self) -> None:
        self.file_question()
        owner = staff.snapshot().by_doc(remote.local_machine(), self.doc)
        assert owner is not None
        timer = self.state / f"notifier/showrunner-{self.fixture_staff_id()}"
        shutil.rmtree(timer)
        _ = staff.rename(owner.id, "different-display-name")
        with mock.patch.dict(os.environ, self.env), production_paths(self.env):
            identities = registration.QuestionStaff.read()
            self.assertEqual(identities.owner(self.doc).name, "different-display-name")
            self.assertEqual(identities.documents()["different-display-name"].doc, owner.doc)
            self.assertEqual(registration.outstanding_file("different-display-name", identities=identities),
                             self.state / "showrunner/outstanding" / f"{owner.id}.json")
        listed = self.run_command("open")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertIn("Keep the layout?", listed.stdout)
        answered = self.run_command("answer", "--item", "Choose the layout")
        self.assertEqual(answered.returncode, 0, answered.stdout + answered.stderr)
        self.assertEqual(self.question_rows("different-display-name"), [])
        self.assertFalse(timer.exists())
        self.assertFalse((self.state / "showrunner/outstanding/example.json").exists())

    def test_reader_preserves_review_timing_and_rank_after_migration(self) -> None:
        legacy = {"since": "2026-10-06T08:00", "text": "Choose the layout",
                                        "question": "Keep the layout?", "review_unavailable": "offline",
                                        "asked_by": str(self.asker_id), "after": "2099-01-02T08:00",
                                        "urgency": "soon", "due": "2099-01-03", "follows": "Earlier choice"}
        _ = self.outstanding().write_text(json.dumps([legacy]))
        self.migrate()
        with self.forbid_legacy_question_access():
            after = registration.read_open_items(self.outstanding())
        self.assertEqual(len(after), 1)
        item = after[0]
        self.assertIsInstance(item, registration.ReviewUnavailableOutstandingQuestion)
        assert isinstance(item, registration.ReviewUnavailableOutstandingQuestion)
        self.assertEqual((item.text, item.question, item.asked_by),
                         ("Choose the layout", "Keep the layout?", self.asker_id))
        self.assertEqual(item.since, datetime(2026, 10, 6, 8))
        self.assertEqual(item.reason, "offline")
        self.assertEqual(item.timing, registration.DeferredUntil(datetime(2099, 1, 2, 8)))
        self.assertEqual(item.rank.follows, "Earlier choice")

        path = self.outstanding()
        for invalid in ("2099-02-29T08:00", "2099-01-02T24:00"):
            with self.subTest(after=invalid):
                with self.assertRaisesRegex(registration.InputError, r"\[0\]\.after: expected a valid YYYY-MM-DDTHH:MM"):
                    _ = registration.parse_outstanding_entries([{**legacy, "after": invalid}], path)


if __name__ == "__main__":
    _ = unittest.main()
