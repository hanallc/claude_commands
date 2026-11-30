"""Check goal cards and worker holds in prompt context."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from functools import cached_property
from importlib import import_module
from io import StringIO
from pathlib import Path
from typing import cast, final, override
from unittest.mock import Mock, patch

from scripts.hooks import conversation_pause, goal_card
from scripts.lib import script_prompts
from scripts.message import escalate
from scripts.production import goal, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member
from scripts.production.test_holds import write_holds_config


HOOK = import_module("scripts.hooks.user-prompt-submit-conversation-pause")
WORDS = "What is the main goal?"
HOLD_PROMPT_TIME = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
HOLDS_RULE = "A limit on workers in a message is not valid."


@final
class GoalCardPromptTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.root / "config"
        write_holds_config(config)
        _ = (config / "idle_update.conf").write_text(
            "# whole: 1..120\nafter_minutes=5\n"
            + "# whole: 1..240\nrenew_minutes=10\n"
            + "# whole: 1..365\nretention_days=8\n", encoding="utf-8",
        )
        _ = (config / "script_prompts.conf").write_text("# whole: 1..\nmax_records=20\n", encoding="utf-8")
        _ = (config / "send.conf").write_text("# one of: on, off\nreview_hold=off\n", encoding="utf-8")
        _ = self.enterContext(patch.object(escalate, "STATE", self.root / "escalate"))
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause"),
            "CONVERSATION_PAUSE_NOW_EPOCH": "1000",
            "CONF_DIR": str(config),
            "HERDR_PANE_ID": "goal-fixture-pane",
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            "USER_ZONE": "Asia/Kolkata",
            "XDG_STATE_HOME": str(self.root / "xdg-state"),
        })))

    @cached_property
    def producer(self) -> staff.StaffRow:
        return fixture_member("producer", name="goal-producer")

    def publish_card(self) -> str:
        return goal.save(self.producer.id,
                         goal.GoalRecord(keeper=self.producer.id, item="L1", blocked="", faster="",
                                         noted_at=""),
                         goal.ItemStatus("Publish the panel", "Working", "2026-11-25"))

    def run_prompt(self, session_id: str, prompt: str, *, agent_id: str = "", codex: bool = False) -> object:
        result, errors = self.prompt_result(session_id, prompt, agent_id=agent_id, codex=codex)
        self.assertEqual(errors, "")
        return result

    def prompt_result(self, session_id: str, prompt: str, *, agent_id: str = "", codex: bool = False
                      ) -> tuple[object, str]:
        payload = {"session_id": session_id, "prompt": prompt}
        if agent_id:
            payload["agent_id"] = agent_id
        if codex:
            payload["hook_event_name"] = "UserPromptSubmit"
        identity = {"CODEX_THREAD_ID": session_id, "CLAUDE_CODE_SESSION_ID": ""} if codex else {
            "CLAUDE_CODE_SESSION_ID": session_id,
        }
        output, errors = StringIO(), StringIO()
        main = goal_card.main if codex else cast(Callable[[], None], getattr(HOOK, "main"))
        with (patch.dict(os.environ, identity),
              patch("sys.stdin", StringIO(json.dumps(payload))), redirect_stdout(output), redirect_stderr(errors)):
            main()
        result: object = cast(object, json.loads(output.getvalue())) if output.getvalue() else {}
        return result, errors.getvalue()

    def assert_context(self, result: object, context: str) -> None:
        self.assertEqual(result, {"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": context,
        }})

    def test_typed_producer_prompt_reads_the_ready_card_once(self) -> None:
        card = self.publish_card()
        with (patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read,
              patch.object(conversation_pause, "session_staff", wraps=conversation_pause.session_staff) as staff_read):
            result = self.run_prompt(self.producer.current_session, WORDS)
        card_path = goal.card_path(self.producer.id)
        paths = [cast(Path, call.args[0]) for call in read.call_args_list]
        self.assertEqual([path for path in paths if path.parent == card_path.parent], [card_path])
        staff_read.assert_called_once_with(self.producer.current_session)
        self.assert_context(result, card)

    def test_producer_without_a_mark_gets_the_no_goal_line(self) -> None:
        self.assert_context(self.run_prompt(self.producer.current_session, WORDS), "No main goal set.")

    def test_non_producer_prompts_do_not_read_a_goal_card(self) -> None:
        other = fixture_member("showrunner", name="production")
        with patch.object(goal, "read_card") as read:
            for session_id in (other.current_session, "missing-session"):
                with self.subTest(session_id=session_id):
                    self.assertEqual(self.run_prompt(session_id, WORDS), {})
            read.assert_not_called()

    def test_peer_hook_and_scheduled_prompts_do_not_read_the_card(self) -> None:
        session_id = self.producer.current_session
        card = self.publish_card()
        script_prompts.record("goal-fixture-pane", "A pane command")
        script_prompts.record(f"session:{session_id}", "A session command")
        conversation_pause.write_scheduled_task_prompts(session_id, (
            conversation_pause.ScheduledTaskPrompt("one", "A task prompt", False),
        ))
        with patch.object(goal, "read_card", wraps=goal.read_card) as read:
            for prompt in (
                '<cross-session-message from-name="peer">Hello</cross-session-message>',
                '<system-reminder source="script">Run it</system-reminder>',
                "A pane command",
                "A session command",
                "A task prompt",
            ):
                with self.subTest(prompt=prompt):
                    self.assertEqual(self.run_prompt(session_id, prompt), {})
            read.assert_not_called()
            self.assert_context(self.run_prompt(session_id, "A session command"), card)
            read.assert_called_once_with(self.producer.id)

    def test_agent_prompt_skips_the_card(self) -> None:
        with patch.object(goal, "read_card") as read:
            self.assertEqual(self.run_prompt(self.producer.current_session, WORDS, agent_id="helper"), {})
        read.assert_not_called()

    def test_the_card_comes_before_idle_update_text(self) -> None:
        card = self.publish_card()
        with patch.object(HOOK, "_idle_update_context", return_value="Idle update text."):
            result = self.run_prompt(self.producer.current_session, WORDS)
        self.assert_context(result, f"{card}\n\nIdle update text.")

    def test_unreadable_card_leaves_the_other_prompt_context(self) -> None:
        path = goal.card_path(self.producer.id)
        with patch.object(HOOK, "_idle_update_context", return_value="Idle update text."):
            path.mkdir(parents=True)
            self.assert_context(self.run_prompt(self.producer.current_session, WORDS), "Idle update text.")
            path.rmdir()
            _ = path.write_bytes(b"\xff")
            self.assert_context(self.run_prompt(self.producer.current_session, WORDS), "Idle update text.")

    def test_codex_typed_producer_prompt_reads_the_ready_card_once(self) -> None:
        card = self.publish_card()
        with patch.object(goal, "read_card", wraps=goal.read_card) as read:
            self.assert_context(self.run_prompt(self.producer.current_session, WORDS, codex=True), card)
        read.assert_called_once_with(self.producer.id)

    def test_codex_producer_without_a_mark_gets_the_no_goal_line(self) -> None:
        self.assert_context(self.run_prompt(self.producer.current_session, WORDS, codex=True), "No main goal set.")

    def test_codex_non_producer_and_agent_prompts_skip_the_card(self) -> None:
        other = fixture_member("showrunner", name="production")
        with patch.object(goal, "read_card") as read:
            self.assertEqual(self.run_prompt(other.current_session, WORDS, codex=True), {})
            self.assertEqual(self.run_prompt(self.producer.current_session, WORDS, agent_id="helper", codex=True), {})
        read.assert_not_called()

    def test_codex_peer_hook_and_scheduled_prompts_skip_the_card(self) -> None:
        session_id = self.producer.current_session
        script_prompts.record("goal-fixture-pane", "A pane command")
        conversation_pause.write_scheduled_task_prompts(session_id, (
            conversation_pause.ScheduledTaskPrompt("one", "A task prompt", False),
        ))
        with patch.object(goal, "read_card", wraps=goal.read_card) as read:
            for prompt in (
                '<cross-session-message from-name="peer">Hello</cross-session-message>',
                "Review available.\nSender native id: codex:other-session\nRead the review.",
                '<system-reminder source="script">Run it</system-reminder>',
                "A pane command",
                "A task prompt",
            ):
                with self.subTest(prompt=prompt):
                    self.assertEqual(self.run_prompt(session_id, prompt, codex=True), {})
            read.assert_not_called()
            self.assert_context(self.run_prompt(session_id, "A task prompt", codex=True), "No main goal set.")
            read.assert_called_once_with(self.producer.id)

    def test_both_hooks_show_the_stale_line(self) -> None:
        _ = self.publish_card()
        path = goal.card_path(self.producer.id)
        record = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        record["card"] = goal.STALE_CARD
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        for codex in (False, True):
            with self.subTest(codex=codex):
                self.assert_context(self.run_prompt(self.producer.current_session, WORDS, codex=codex),
                                    "Card is stale: run goal.py card.")

    def test_director_prompts_show_the_holds_in_force(self) -> None:
        showrunner, director, worker = self.tree()
        _ = staff.set_run(director.id, staff.OpenRun(self.root / "run"))
        timer = self.root / "notifier" / f"showrunner-{showrunner.id}"
        timer.mkdir(parents=True)
        _ = (timer / "conf").write_text(f"TARGET=session:{showrunner.id}\n", encoding="utf-8")
        _ = (timer / "state").write_text("ENABLED=0\n", encoding="utf-8")
        registry = self.root / "xdg-state" / "holds.json"
        registry.parent.mkdir()
        entries = [{
            "id": scope, "scope": scope, "quote": quote,
            "source": str(self.root / "fixture.jsonl"), "verified_date": "2026-11-30",
            "start": "2026-11-30T10:00:00+00:00", "end": f"2026-11-30T{end}:00:00+00:00",
        } for scope, quote, end in (
            ("workers", "Pause worker starts.", "13"),
            ("codex", "Pause Codex starts.", "14"),
            ("account:claude2", "Keep the account free.", "11"),
        )]
        active_context = (
            'Holds in force: workers until 2026-11-30T18:30:00+05:30: "Pause worker starts." '
            + 'Holds in force: codex until 2026-11-30T19:30:00+05:30: "Pause Codex starts." '
            + HOLDS_RULE
        )
        peer_prompt = '<cross-session-message from-name="peer">Check the current team.</cross-session-message>'
        for member, prompt, records, context in (
            (director, WORDS, [], f"Holds in force: none. {HOLDS_RULE}"),
            (showrunner, peer_prompt, entries, active_context),
            (worker, WORDS, entries, ""),
        ):
            _ = registry.write_text(json.dumps(records), encoding="utf-8")
            for codex in (False, True):
                clock = Mock(now=Mock(return_value=HOLD_PROMPT_TIME))
                with (self.subTest(role=member.kind, codex=codex),
                      patch.object(goal_card, "datetime", clock),
                      patch.object(HOOK, "_record_activity"),
                      patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened):
                    result = self.run_prompt(member.current_session, prompt, codex=codex)
                    paths = [cast(Path, call.args[0]) for call in opened.call_args_list]
                    if context:
                        self.assert_context(result, context)
                        self.assertEqual(paths.count(registry), 1)
                    else:
                        self.assertEqual(result, {})
                        self.assertNotIn(registry, paths)

    def test_unreadable_holds_registry_leaves_the_other_prompt_context(self) -> None:
        director = fixture_member("showrunner", name="holds-showrunner")
        _ = staff.set_run(director.id, staff.OpenRun(self.root / "run"))
        registry = self.root / "xdg-state" / "holds.json"
        registry.mkdir(parents=True)
        with (patch.object(HOOK, "_record_activity"),
              patch.object(HOOK, "_idle_update_context", return_value="Idle update text.")):
            result, errors = self.prompt_result(director.current_session, WORDS)
        self.assert_context(result, "Idle update text.")
        self.assertEqual(len(errors.splitlines()), 1)
        self.assertIn("warning", errors.lower())
        self.assertIn(str(registry), errors)
