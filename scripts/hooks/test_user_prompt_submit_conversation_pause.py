"""Verify goal cards and auto silence activity through the Claude and Codex prompt hooks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, chdir, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timezone
from functools import cached_property
from importlib import import_module
from io import StringIO
from pathlib import Path
from typing import TextIO, cast, final, override
from unittest.mock import Mock, patch

from scripts.hooks import conversation_pause, goal_card, prompt_steps
from scripts.lib import script_prompts, time_limit
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.testing_marker import mark_test_run_folder
from scripts.production import courier_index, goal, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member, isolated_staff_file


HOOK = import_module("scripts.hooks.user-prompt-submit-conversation-pause")
WORDS = "What is the main goal?"
# The first lines Claude Code types for a /loop timer (ScheduleWakeup and cron).
LOOP_PROMPTS = (
    "# Autonomous loop tick (dynamic pacing)\n\nRun the autonomous check using the loop instructions.",
    "# Autonomous loop check\n\nYou're being invoked on a timer while the user is away or occupied.",
)
HOLD_PROMPT_TIME = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
HOLDS_RULE = "A limit on workers in a message is not valid."


@final
class GoalCardPromptTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause"),
            "CONVERSATION_PAUSE_NOW_EPOCH": "1000",
            "CONF_DIR": str(Path(__file__).resolve().parents[2] / "config"),
            "HERDR_PANE_ID": "goal-fixture-pane",
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            "USER_ZONE": "Asia/Kolkata",
            "XDG_STATE_HOME": str(self.root / "xdg-state"),
        })))
        # A typed prompt records activity in every session: keep it off the live auto silence state.
        _ = self.enterContext(cast(AbstractContextManager[object], patch.object(prompt_steps, "record_activity")))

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

    def test_unreadable_card_leaves_the_other_prompt_context(self) -> None:
        path = goal.card_path(self.producer.id)
        pause = conversation_pause.ContextOnly("Pause context.")
        with patch.object(conversation_pause, "message_arrived", return_value=pause):
            path.mkdir(parents=True)
            self.assert_context(self.run_prompt(self.producer.current_session, WORDS), pause.context)
            path.rmdir()
            _ = path.write_bytes(b"\xff")
            self.assert_context(self.run_prompt(self.producer.current_session, WORDS), pause.context)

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
                      patch.object(prompt_steps, "record_activity"),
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
        with (patch.object(prompt_steps, "record_activity"),
              patch.object(goal_card, "context", return_value="Goal text.")):
            result, errors = self.prompt_result(director.current_session, WORDS)
        self.assert_context(result, "Goal text.")
        self.assertEqual(len(errors.splitlines()), 1)
        self.assertIn("warning", errors.lower())
        self.assertIn(str(registry), errors)


@final
class ProducerActivityTests(StaffTestCase):
    """nate's typed prompt in a producer tab reaches auto silence; other prompts there do not."""

    spawned: list[list[str]] = []
    session: str = ""

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            "CONVERSATION_PAUSE_NOW_EPOCH": "1000",
            "CONF_DIR": str(Path(__file__).resolve().parents[2] / "config"),
            "HERDR_PANE_ID": "w3:p2",
            "AUTO_SILENCE_COMMAND": "auto-silence-fixture",
        })))
        self.session = fixture_member("producer", name="morty-fixture").current_session
        self.spawned = []

        def spawn(_path: str, command: list[str], _environment: object, **_options: object) -> int:
            self.spawned.append(command)
            return 0

        _ = self.enterContext(cast(AbstractContextManager[object], patch("os.posix_spawnp", new=spawn)))

    def activity(self, prompt: str) -> list[list[str]]:
        self.spawned.clear()
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": self.session}),
              patch.object(prompt_steps, "record_typed_prompt"),
              patch("sys.stdin", StringIO(json.dumps({"session_id": self.session, "prompt": prompt}))),
              redirect_stdout(StringIO())):
            cast(Callable[[], None], getattr(HOOK, "main"))()
        return [call for call in self.spawned if call[:1] == ["auto-silence-fixture"]]

    def test_a_typed_prompt_in_a_producer_tab_records_user_activity(self) -> None:
        self.assertFalse(conversation_pause.is_showrunner_or_unit_director(self.session))
        self.assertEqual(self.activity("fix it"), [[
            "auto-silence-fixture", "active", "--source", "UserTypedPrompt", "--session-id", self.session,
            "--pane-id", "w3:p2", "--prompt-hash", hashlib.sha256(b"fix it").hexdigest()]])

    def test_other_prompts_in_a_producer_tab_record_no_activity(self) -> None:
        for prompt in ('<cross-session-message from="uds:/x" from-name="bob">go</cross-session-message>',
                       "<task-notification>done</task-notification>", *LOOP_PROMPTS):
            with self.subTest(prompt=prompt[:30]):
                self.assertEqual(self.activity(prompt), [])

    def test_the_loop_timer_prompts_are_script_prompts(self) -> None:
        name = prompt_steps.activity_name
        for prompt in LOOP_PROMPTS:
            with self.subTest(prompt=prompt[:30]):
                source = conversation_pause.prompt_source(prompt, frozenset, tuple, lambda _text: False)
                self.assertIs(source, conversation_pause.PromptSource.SCHEDULED)
                self.assertEqual(name(source, prompt), "ScriptPrompt")
        quoted = f"Why does this say: {LOOP_PROMPTS[0]}"
        self.assertIs(conversation_pause.prompt_source(quoted, frozenset, tuple, lambda _text: False),
                      conversation_pause.PromptSource.TYPED)


@final
class CourierPromptTests(StaffTestCase):
    """The Claude hook gives cargo-courier the time of a typed prompt. A small program below the test root takes the call."""

    session: str = ""
    program: Path = Path()
    calls: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.program, self.calls = self.root / "bin/cargo-courier", self.root / "courier.calls"
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            "ESCALATE_STATE_DIR": str(self.root / "escalate"),
            "CONVERSATION_PAUSE_NOW_EPOCH": "1000",
            "CONF_DIR": str(Path(__file__).resolve().parents[2] / "config"),
            "HERDR_PANE_ID": "courier-fixture-pane",
            "AUTO_SILENCE_COMMAND": "true",
        })))
        # A slow start of the program on a loaded machine does not reach the limit.
        _ = self.enterContext(patch.object(prompt_steps, "COURIER_PROMPT_SECONDS", TEST_HANG_GUARD_SECS))
        self.session = fixture_member("producer", name="courier-producer").current_session

    def install(self, ending: str = "") -> None:
        """Install a program that saves its arguments, one on each line, and then runs the shell text."""
        _ = self.program.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{self.calls}'\n{ending}\n")
        self.program.chmod(0o755)

    def assert_later_steps_run(self, prompt: str = WORDS, **fields: str) -> None:
        """Check a step in the middle of the hook, the output at its end, and that no error is printed."""
        output, errors = StringIO(), StringIO()
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": self.session}),
              patch.object(prompt_steps, "record_typed_prompt"), patch.object(prompt_steps, "record_activity") as activity,
              patch("sys.stdin", StringIO(json.dumps({"session_id": self.session, "prompt": prompt, **fields}))),
              redirect_stdout(output), redirect_stderr(errors)):
            cast(Callable[[], None], getattr(HOOK, "main"))()
        activity.assert_called_once()
        self.assertIn("No main goal set.", output.getvalue())
        self.assertEqual(errors.getvalue(), "")

    def test_a_typed_prompt_gives_its_time_one_time(self) -> None:
        self.install()
        before = datetime.now(UTC)
        self.assert_later_steps_run()
        *words, at = self.calls.read_text().splitlines()
        self.assertEqual(words, ["prompt", "record", "--native", f"session:{self.session}", "--at"])
        self.assertRegex(at, re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$"))
        self.assertTrue(before <= datetime.fromisoformat(at) <= datetime.now(UTC), at)

    def test_the_call_comes_before_the_first_later_step(self) -> None:
        self.install()
        called: list[bool] = []

        def arrival(_prompt: prompt_steps.SubmittedPrompt) -> None:
            called.append(self.calls.exists())

        with patch.object(prompt_steps, "record_arrival", arrival):
            self.assert_later_steps_run()
        self.assertEqual(called, [True])

    def test_other_prompts_give_no_time(self) -> None:
        self.install()
        script_prompts.record("courier-fixture-pane", "A pane command")
        for prompt, fields in (
            ('<cross-session-message from="uds:/x" from-name="bob">go</cross-session-message>', {}),
            ("A pane command", {}),
            ("<task-notification>done</task-notification>", {}),
            (WORDS, {"agent_id": "helper"}),
        ):
            with (self.subTest(prompt=prompt[:30]), patch.object(prompt_steps, "record_activity"),
                  patch("sys.stdin", StringIO(json.dumps({"session_id": self.session, "prompt": prompt, **fields}))),
                  redirect_stdout(StringIO())):
                cast(Callable[[], None], getattr(HOOK, "main"))()
                self.assertFalse(self.calls.exists())

    def test_an_absent_program_and_a_refusal_change_nothing(self) -> None:
        self.assert_later_steps_run()
        self.install("exit 3")
        self.assert_later_steps_run()
        self.assertTrue(self.calls.exists())
        self.calls.unlink()
        with patch.object(courier_index, "find_courier", side_effect=RuntimeError("no home")):
            self.assert_later_steps_run()
        self.assertFalse(self.calls.exists())

    def test_the_search_for_the_program_takes_no_time_from_the_call(self) -> None:
        found: list[float] = []
        limits: list[float] = []

        def search() -> str:
            found.append(time.monotonic())
            return str(self.program)

        def run(deadline: float, *_arguments: object, **_options: object) -> None:
            limits.append(deadline)

        with patch.object(courier_index, "find_courier", search), patch.object(time_limit, "run", run):
            self.assert_later_steps_run()
        self.assertGreaterEqual(limits[0], found[0] + TEST_HANG_GUARD_SECS)

    def test_the_output_of_the_program_does_not_reach_the_model(self) -> None:
        self.install("printf 'DAMAGED \\377{'; printf 'DAMAGED' >&2")
        # Only a real process shows the output of a child of the hook.
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("user-prompt-submit-conversation-pause.py"))],
                              input=json.dumps({"session_id": self.session, "prompt": WORDS}).encode(),
                              env={**os.environ, "CLAUDE_CODE_SESSION_ID": self.session,
                                   "CONVERSATION_PAUSE_HOOK_BUDGET": str(TEST_HANG_GUARD_SECS)}, capture_output=True,
                              timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertTrue(self.calls.exists())
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertIn("No main goal set.", str(cast(object, json.loads(done.stdout))))
        self.assertNotIn(b"DAMAGED", done.stdout)

    def test_a_program_that_hangs_is_stopped_with_its_children(self) -> None:
        fifo = self.root / "alive"
        os.mkfifo(fifo)
        self.install(f"exec 3>'{fifo}'\nsleep 600 &\necho started >&3\nwait")
        start = subprocess.Popen
        alive: list[TextIO] = []

        def launch(command: list[str], **options: object) -> subprocess.Popen[bytes]:
            child = cast("Callable[..., subprocess.Popen[bytes]]", start)(command, **options)
            # The open waits for the program, so the limit ends only after the program and its child run.
            alive.append(self.enterContext(fifo.open(encoding="utf-8")))
            self.assertEqual(alive[0].readline(), "started\n")
            return child

        with patch.object(prompt_steps, "COURIER_PROMPT_SECONDS", 0.1), patch.object(subprocess, "Popen", launch):
            self.assert_later_steps_run()
        # The end of the file comes when no process of the program holds it.
        self.assertEqual([stream.read() for stream in alive], [""])

    def test_a_fixture_does_not_find_a_program_of_this_machine(self) -> None:
        with tempfile.TemporaryDirectory() as machine, tempfile.TemporaryDirectory() as fixture:
            for name in ("cargo-courier", "cargo-other"):
                Path(machine, name).touch(0o755)
            # The empty entry is the current folder.
            environment = {"PATH": f"{os.pathsep}{machine}"}
            programs: list[Path] = []
            with (chdir(machine), patch.dict(os.environ, environment),
                  isolated_staff_file(Path(fixture) / "staff.json", environment)):
                for search in (os.environ["PATH"], environment["PATH"]):
                    self.assertIsNone(shutil.which("cargo-courier", path=search))
                    program = shutil.which("cargo-other", path=search)
                    self.assertIsNotNone(program)
                    programs.append(Path(cast(str, program)))
                self.assertRaises(courier_index.CourierAbsent, courier_index.find_courier)
                environment["PATH"] += f"{os.pathsep}/added"
            self.assertEqual(environment["PATH"], f"{os.pathsep}{machine}{os.pathsep}/added")
            for program in programs:
                self.assertTrue(program.is_file(), program)

    def test_nested_fixtures_keep_program_paths_and_restore_the_search_order(self) -> None:
        machine = self.root / "machine"
        machine.mkdir()
        for name in ("cargo-courier", "cargo-other", "cargo-stable"):
            (machine / name).touch(0o755)
        staff_file = self.root / "fixture/staff.json"
        staff_file.parent.mkdir()
        environment = {"PATH": str(machine)}
        with tempfile.TemporaryDirectory() as run, mark_test_run_folder(Path(run)):
            with isolated_staff_file(staff_file, environment):
                program = shutil.which("cargo-stable", path=environment["PATH"])
                self.assertIsNotNone(program)
                saved = Path(cast(str, program))
                search = os.pathsep.join((environment["PATH"], "/keep", str(machine)))
                inner = {"PATH": search}
                with isolated_staff_file(staff_file, inner):
                    self.assertIsNone(shutil.which("cargo-courier", path=inner["PATH"]))
                with self.subTest("restore the inner PATH"):
                    self.assertEqual(inner["PATH"], search)

            saved.with_name("cargo-other").unlink()
            (machine / "cargo-new").touch(0o755)
            with isolated_staff_file(staff_file, environment):
                for name in ("cargo-other", "cargo-new"):
                    with self.subTest(program=name):
                        self.assertEqual(shutil.which(name, path=environment["PATH"]), str(saved.with_name(name)))

        with self.subTest("keep the path after the nested run"):
            self.assertTrue(saved.is_file(), saved)
