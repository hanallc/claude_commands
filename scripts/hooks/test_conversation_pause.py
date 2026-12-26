"""Conversation pauses isolate reports until a quiet session chooses to return them."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import cast, override
from unittest.mock import patch


from scripts.production import session_pane
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id
from scripts.herdr import pane_reader, herdr
from scripts.message import review_hold, send
from scripts.message.relay_identity import relay_session_name
from scripts.message.test_review_hold import held_release_inbox, use_local_timer
from scripts.production.unit_lookup import Place
from scripts.hooks import hook_dispatch
from scripts.lib import script_prompts, test_hang_guard
from scripts.lib.script_envelope import script_prompt
from scripts.lint.memory_test_support import write_config_fixture
from scripts.hooks.conversation_pause_test_support import (
    ASK_AGAIN, IDLE_NOTICE, NO_CONTEXT, NOW, OTHER_ANSWER_CONTEXT, PAUSE_CONTEXT, PROMPT_HOOK,
    QUESTION, RETURN_SCHEDULE, SESSION, SETTINGS, ConversationPauseFixture,
    asked_not_read, asked_read, conversation_pause, cross_session, scheduled_wakeup,
)


HOLDS_CONTEXT = "Holds in force: none. A limit on workers in a message is not valid."


class ConversationPauseRegistrationTests(unittest.TestCase):
    def test_pause_cases_keep_state_in_their_own_fixture_home(self) -> None:
        cases = (
            "test_second_pause_preserves_messages_from_an_unconfirmed_continuation",
            "test_second_pause_reuses_the_key_for_a_sealed_batch_with_a_lost_receipt",
            "test_manual_clear_preserves_the_continuation_for_held_messages",
            "test_claude_prompt_adds_the_hold_only_for_the_paused_director",
            "test_prompt_reuses_one_staff_read_for_activity_hold_and_timer_pause",
        )
        suite = unittest.TestSuite(ConversationPauseTests(case) for case in cases)
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            caller = Path(directory)
            state = caller / "xdg"
            with (patch.dict(os.environ, {"HOME": str(caller), "XDG_STATE_HOME": str(state)}),
                  patch.object(send, "STATE", state / "message")):
                result = unittest.TextTestRunner(stream=output).run(suite)
            outside = (caller / ".local/state/adhoc_review", caller / ".local/state/message", state / "message")
            self.assertEqual([path for path in outside if path.exists()], [], output.getvalue())
        self.assertTrue(result.wasSuccessful(), output.getvalue())

    def test_settings_registers_hooks_and_permission_once(self) -> None:
        settings = cast(dict[str, object], json.loads(SETTINGS.read_text()))
        hooks = cast(dict[str, list[dict[str, object]]], settings["hooks"])

        def registered_commands(groups: list[dict[str, object]]) -> list[str]:
            commands: list[str] = []
            for group in groups:
                registered = cast(list[dict[str, object]], group["hooks"])
                commands.extend(
                    command
                    for hook in registered
                    if isinstance(command := hook.get("command"), str)
                )
            return commands

        prompt_command = (
            '"$HOME/.claude/scripts/lib/py" '
            '"$HOME/.claude/scripts/hooks/user-prompt-submit-conversation-pause.py"'
        )
        self.assertEqual(
            registered_commands(hooks["UserPromptSubmit"]).count(prompt_command), 1
        )
        for group in hooks["SessionStart"]:
            if group["matcher"] == "startup|resume|clear|compact":
                start_commands = registered_commands([group])
                break
        else:
            self.fail("The startup, resume, clear, and compact hooks need a SessionStart group.")
        self.assertEqual(
            sum(command.endswith('/session-start-review-hold.py"') for command in start_commands), 1
        )

        stop_command = (
            '"$HOME/.claude/scripts/lib/py" '
            '"$HOME/.claude/scripts/hooks/hook_dispatch.py" stop'
        )
        self.assertEqual(registered_commands(hooks["Stop"]).count(stop_command), 1)
        self.assertIn("stop-conversation-pause.py", [spec.filename for spec in hook_dispatch.STOP])

        resume_prefix = conversation_pause.RESUME_COMMAND.rsplit(" ", 1)[0]
        self.assertEqual(
            conversation_pause.KEEP_COMMAND.rsplit(" ", 1)[0], resume_prefix
        )
        permissions = cast(dict[str, object], settings["permissions"])
        allow = cast(list[str], permissions["allow"])
        self.assertEqual(allow.count(f"Bash({resume_prefix} *)"), 1)


class ConversationPauseTests(ConversationPauseFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.environment["XDG_STATE_HOME"] = str(self.root / "state")
        paths = {name: self.environment[name] for name in ("HOME", "XDG_STATE_HOME")}
        _ = cast(object, self.enterContext(patch.dict(os.environ, paths)))
        _ = self.enterContext(patch.object(send, "STATE", review_hold.message_state_directory()))
        state = self.root / "state"
        state.mkdir(parents=True, exist_ok=True)
        _ = (state / "holds.json").write_text("[]", encoding="utf-8")

    def assert_holds_only(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(self.parsed_reply(result), {"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": HOLDS_CONTEXT,
        }})

    def test_second_pause_preserves_messages_from_an_unconfirmed_continuation(self) -> None:
        director = fixture_member("showrunner", name="director")
        first = staff.Paused("2026-11-24T08:31:00-08:00", "operator", "first pause")
        second = replace(first, since="2026-11-24T09:31:00-08:00")
        _ = staff.set_hold(director.id, first)
        old = staff.begin_resume(director.id, first)
        first_hold = review_hold.director_pause(old, directory=review_hold.message_state_directory())
        assert isinstance(first_hold, review_hold.DirectorPauseHold)
        first_hold.keep_review((review_hold.ReviewMessage("impl", 100, "Report for the first pause."),), 100)
        first_batch = first_hold.path.read_text()
        paused_again = staff.set_hold(director.id, second)
        self.assertEqual(paused_again.resume_pending, staff.NoPendingResume())
        new = staff.begin_resume(director.id, second)
        assert isinstance(new.resume_pending, staff.ResumePending)
        self.assertEqual(new.resume_pending.key, second.resume_key(director.id))
        second_hold = review_hold.director_pause(new, directory=review_hold.message_state_directory())
        assert isinstance(second_hold, review_hold.DirectorPauseHold)
        second_hold.keep_review((review_hold.ReviewMessage("impl", 200, "Report for the second pause."),), 200)
        _ = second_hold.continuation_notice()
        batch = second_hold.sealed_path.read_text()
        self.assertEqual(batch.count("Report for the first pause."), 1)
        self.assertEqual(batch.count("Report for the second pause."), 1)
        self.assertNotIn("Report for the second pause.", first_batch)

    def test_second_pause_reuses_the_key_for_a_sealed_batch_with_a_lost_receipt(self) -> None:
        director = fixture_member("showrunner", name="director")
        first = staff.Paused("2026-11-24T08:31:00-08:00", "operator", "first pause")
        second = replace(first, since="2026-11-24T09:31:00-08:00")
        directory = review_hold.message_state_directory()
        _ = staff.set_hold(director.id, first)
        old = staff.begin_resume(director.id, first)
        hold = review_hold.director_pause(old, directory=directory)
        assert isinstance(hold, review_hold.DirectorPauseHold)
        hold.keep_review((review_hold.ReviewMessage("impl", 100, "The director read this batch."),), 100)
        _ = hold.continuation_notice()
        sealed = hold.sealed_path.read_text()

        paused = staff.set_hold(director.id, second)
        self.assertEqual(paused.resume_pending, old.resume_pending)
        newer_hold = review_hold.director_pause(paused, directory=directory)
        assert isinstance(newer_hold, review_hold.DirectorPauseHold)
        newer_hold.keep_review((review_hold.ReviewMessage("impl", 200, "Mail during the second pause."),), 200)
        retry = staff.begin_resume(director.id, second)
        assert isinstance(retry.resume_pending, staff.ResumePending)
        key = retry.resume_pending.key
        self.assertEqual(key, hold.continuation_key)
        def deliver_followup(options: send.Options) -> send.Result:
            self.assertEqual(options.key, hold.followup_key)
            self.assertEqual(options.to, f"session:{director.current_session}")
            self.assertTrue(options.once_per_key)
            notice = review_hold.PauseFiles(director.id, key).followup()
            assert isinstance(notice, review_hold.PauseFollowup)
            late = notice.path.read_text()
            self.assertIn("Mail during the second pause.", late)
            self.assertNotIn("The director read this batch.", late)
            return send.Result("sent", "fixture accepted the follow-up")

        with patch.object(send, "send_with_membership", side_effect=deliver_followup) as delivery:
            send.record_once(key)
            options = send.parse(["--here", "--to", f"session:{director.current_session}", "--from", "shutdown",
                                  "--summary", "agents lifecycle",
                                  "--key", key, "--once-per-key", "--text", "Continue where you stopped."])
            self.assertEqual(send.send(options), send.Result("skipped", send.ONCE_ACCEPTED))
            finished = staff.finish_resume(director.id, key)
            self.assertEqual(send.pending(f"session:{director.current_session}"), "")
        self.assertEqual(finished.resume_pending, staff.NoPendingResume())
        self.assertEqual(hold.sealed_path.read_text(), sealed)
        delivery.assert_called_once()

    def test_report_in_a_new_pause_does_not_delay_the_completed_resume(self) -> None:
        director = fixture_member("showrunner", name="director")
        first = staff.Paused("2026-11-24T08:31:00-08:00", "operator", "first pause")
        second = replace(first, since="2026-11-24T09:31:00-08:00")
        directory = review_hold.message_state_directory()
        _ = staff.set_hold(director.id, first)
        pending = staff.begin_resume(director.id, first)
        hold = review_hold.director_pause(pending, directory=directory)
        assert isinstance(hold, review_hold.DirectorPauseHold)
        hold.keep_review((review_hold.ReviewMessage("impl", 100, "Report before the continuation."),), 100)
        _ = hold.continuation_notice()

        def deliver(options: send.Options) -> send.Result:
            self.assertEqual(options.key, hold.continuation_key)
            send.record_once(hold.continuation_key)
            paused = staff.set_hold(director.id, second)
            self.assertEqual(paused.resume_pending, staff.NoPendingResume())
            newer_hold = review_hold.director_pause(paused, directory=directory)
            assert isinstance(newer_hold, review_hold.DirectorPauseHold)
            newer_hold.keep_review((review_hold.ReviewMessage("impl", 200, "Report for the new pause."),), 200)
            return send.Result("sent", "fixture accepted the continuation")

        options = send.parse(["--here", "--to", f"session:{director.current_session}", "--from", "shutdown",
                              "--summary", "agents lifecycle", "--key", hold.continuation_key,
                              "--once-per-key", "--text", "Continue where you stopped."])
        with patch.object(send, "send_with_membership", side_effect=deliver) as transport:
            self.assertEqual(send.send(options).outcome, "sent")
        transport.assert_called_once()
        self.assertIn("Report for the new pause.", hold.path.read_text())
        self.assertNotIn("Report for the new pause.", hold.sealed_path.read_text())

    def test_manual_clear_preserves_the_continuation_for_held_messages(self) -> None:
        director = fixture_member("showrunner", name="director")
        paused = staff.pause(director.id, "maintenance")
        hold = review_hold.director_pause(paused, directory=review_hold.message_state_directory())
        assert isinstance(hold, review_hold.DirectorPauseHold)
        hold.keep_review((review_hold.ReviewMessage("impl", 100, "Report before manual clear."),), 100)
        cleared = staff.resume(director.id)
        self.assertIsInstance(cleared.paused, staff.Active)
        assert isinstance(cleared.resume_pending, staff.ResumePending)
        self.assertEqual(cleared.resume_pending.key, hold.continuation_key)
        recovery = review_hold.director_pause(cleared, directory=review_hold.message_state_directory())
        assert isinstance(recovery, review_hold.DirectorPauseHold)
        _ = recovery.continuation_notice()
        self.assertEqual(recovery.sealed_path.read_text().count("Report before manual clear."), 1)

    def test_claude_prompt_adds_the_hold_only_for_the_paused_director(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = fixture_member("unit", name="selected", parent=owner.id)
        child = fixture_member("worker", name="impl", parent=director.id)
        _ = staff.pause(str(director.id), "maintenance", keep_workers=True)
        prompt = cross_session(child.name, "The worker finished the review.")

        def submit(session_id: str) -> str:
            result = self.run_prompt(prompt, extra={"session_id": session_id})
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        context = conversation_pause.DIRECTOR_HOLD_CONTEXT
        self.assertIn(context, submit(director.current_session))
        self.assertNotIn(context, submit(child.current_session))
        _ = staff.resume(str(director.id))
        self.assertNotIn(context, submit(director.current_session))

    def test_unreadable_staff_reports_the_error_and_keeps_the_native_timer_pause(self) -> None:
        other = self.create_instance("showrunner-other", session_id="another-owner")
        for failure in ("invalid JSON", "directory"):
            with self.subTest(failure=failure):
                session_id = fixture_runtime_id(f"unreadable-{failure}")
                instance = self.create_instance(f"unit-{session_id}", session_id=session_id)
                path = self.root / "staff.json" if failure == "invalid JSON" else self.root
                if failure == "invalid JSON":
                    _ = path.write_text("invalid staff JSON\n")
                self.environment["STAFF_FILE"] = str(path)
                with patch.dict(os.environ, self.environment), self.assertRaises(staff.StaffUnreadable):
                    _ = conversation_pause.director_turn(session_id)
                result = self.run_prompt("hello", extra={"session_id": session_id})
                self.assertEqual(result.returncode, 0, result.stderr)
                detail = "invalid staff JSON:" if failure == "invalid JSON" else "[Errno 21] Is a directory:"
                self.assertIn(
                    f"conversation-pause: timer lookup: cannot read staff record {path}: {detail}",
                    result.stderr,
                )
                reply = cast(dict[str, object], json.loads(result.stdout))
                self.assertEqual(reply["systemMessage"],
                                 f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}")
                self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))
                self.assertTrue((other / "state").read_text().startswith("ENABLED=1\n"))

    def test_prompt_reuses_one_staff_read_for_activity_hold_and_timer_pause(self) -> None:
        for state in ("active", "paused"):
            with self.subTest(state=state):
                owner = fixture_member("showrunner", name=f"one-read-{state}")
                _ = staff.set_run(owner.id, staff.OpenRun(self.root / f"run-{state}"))
                if state == "paused":
                    _ = staff.set_hold(owner.id, staff.Paused("now", "reviewer", "review"))
                timer = self.create_instance(f"showrunner-{owner.id}", session_id=owner.id)
                with patch.object(staff, "_local_fields", wraps=staff._local_fields) as reads:  # pyright: ignore[reportPrivateUsage]
                    result = self.run_prompt("hello", extra={"session_id": owner.current_session})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(reads.call_count, 1)
                reply = cast(dict[str, object], json.loads(result.stdout))
                if state == "paused":
                    self.assertIn("This unit is paused", str(reply))
                    self.assertTrue((timer / "state").read_text().startswith("ENABLED=1\n"))
                else:
                    self.assertIn("Automatic updates paused", str(reply))
                    self.assertTrue((timer / "state").read_text().startswith("ENABLED=0\n"))

    def test_staff_timer_is_found_after_the_showrunner_session_changes(self) -> None:
        owner = fixture_member("showrunner", name="timer-owner")
        timer = self.create_instance(f"showrunner-{owner.id}", session_id=owner.id)
        current = staff.native_id(fixture_runtime_id("timer-owner-cleared"))
        with held_release_inbox(self.root):
            _ = staff.update_current_session(owner.current_session, current)
        unit = self.create_instance("unit-native", session_id=current)
        with patch.dict(os.environ, self.environment):
            self.assertEqual(conversation_pause.session_reports(current), [
                conversation_pause.Report(timer.name, True),
                conversation_pause.Report(unit.name, True),
            ])

    def test_session_lookup_hang_escapes_product_timeout_recovery(self) -> None:
        blocked = self.root / "blocked_lookup.py"
        _ = blocked.write_text("import signal\nsignal.pause()\n")
        blocked.chmod(0o755)
        lookup = self.root / "lookup.py"
        _ = lookup.write_text(
            "from scripts.hooks import conversation_pause\nconversation_pause._session_lookup('session-1')\n"
        )
        with (
            patch.object(conversation_pause, "sessions_command", return_value=[str(blocked)]),
            patch.object(test_hang_guard, "TEST_HANG_GUARD_SECS", 1),
            self.assertRaisesRegex(
                test_hang_guard.FixtureHang,
                r"synchronous fixture hang guard expired.*blocked_lookup\.py",
            ),
        ):
            _ = self.invoke([sys.executable, str(lookup)], env=self.environment)

    def test_relay_wrappers_keep_the_scheduled_sender_and_return_question(self) -> None:
        for sender, expected in (("stall-watch", conversation_pause.PromptSource.SCHEDULED),
                                 ("unit-abc", conversation_pause.PromptSource.SCHEDULED),
                                 ("natedev", conversation_pause.PromptSource.PEER)):
            with self.subTest(sender=sender):
                prompt = cross_session(relay_session_name(sender), "update")
                self.assertIs(conversation_pause.prompt_source(prompt, lambda: frozenset({"unit-abc"}), tuple),
                              expected)
                self.assertFalse(conversation_pause.is_return_question(prompt))
        self.assertTrue(conversation_pause.is_return_question(
            cross_session(relay_session_name(conversation_pause.WATCHER), QUESTION)))

    def test_claude_notice_keeps_the_wrapped_message_source(self) -> None:
        for sender, expected in (("send.py in linus", conversation_pause.PromptSource.PEER),
                                 ("stall-watch", conversation_pause.PromptSource.SCHEDULED)):
            with self.subTest(sender=sender):
                envelope = cross_session(relay_session_name(sender), "Go.")
                prompt = f"Another Claude session sent a message:\n{envelope}\n\nThis came from another Claude session."
                self.assertIs(conversation_pause.prompt_source(prompt, frozenset, tuple), expected)

    def test_prompt_source_rows(self) -> None:
        def unexpected_sender_read() -> frozenset[str]:
            self.fail("sender files were read for a non-cross-session prompt")

        def unexpected_scheduled_prompt_read() -> tuple[str, ...]:
            self.fail("scheduled prompts were read for a notice or cross-session prompt")

        def no_scheduled_prompts() -> tuple[str, ...]:
            return ()

        typed = (
            "hello",
            "   hello",
            "<3 thanks",
            "/unit:report",
            "/compact",
            "From the user (via the showrunner): go on",
            '<pasted_content id="1">code</pasted_content> why?',
            "<div> why",
        )
        for prompt in typed:
            with self.subTest(prompt=prompt):
                self.assertIs(
                    conversation_pause.prompt_source(
                        prompt, unexpected_sender_read, no_scheduled_prompts
                    ),
                    conversation_pause.PromptSource.TYPED,
                )
        self.assertIs(
            conversation_pause.prompt_source(
                cross_session("natedev", "go"),
                frozenset,
                unexpected_scheduled_prompt_read,
            ),
            conversation_pause.PromptSource.PEER,
        )
        for sender in ("stall-watch", "mac-test", "disk_floor", "shutdown"):
            with self.subTest(sender=sender):
                self.assertIs(
                    conversation_pause.prompt_source(
                        cross_session(sender, "go"),
                        frozenset,
                        unexpected_scheduled_prompt_read,
                    ),
                    conversation_pause.PromptSource.SCHEDULED,
                )
        self.assertIs(
            conversation_pause.prompt_source(
                cross_session("unit-abc", "go"),
                lambda: frozenset({"unit-abc"}),
                unexpected_scheduled_prompt_read,
            ),
            conversation_pause.PromptSource.SCHEDULED,
        )
        for prompt in (
            "<task-notification>done</task-notification>",
            "<system-reminder>remember</system-reminder>",
            '<agent-message from="a1">done</agent-message>',
            IDLE_NOTICE,
            "[Cross-session delivery notice] Do not resend now: one of your messages was dropped.",
            "Your claude.ai usage limit has reset. Continue the task you were working on.",
            "",
        ):
            with self.subTest(prompt=prompt):
                self.assertIs(
                    conversation_pause.prompt_source(
                        prompt,
                        unexpected_sender_read,
                        unexpected_scheduled_prompt_read,
                    ),
                    conversation_pause.PromptSource.NOTICE,
                )

    def test_pause_policy_for_each_source_and_session_kind(self) -> None:
        source = conversation_pause.PromptSource
        self.assertTrue(conversation_pause.pauses(source.TYPED))
        for other in (source.PEER, source.SCHEDULED, source.NOTICE):
            self.assertFalse(conversation_pause.pauses(other))

    def test_typed_prompts_record_alert_stamp_with_and_without_reports(self) -> None:
        stamp = self.escalate_root / "typed"
        without_reports = self.run_prompt("hello")
        self.assertEqual(
            (without_reports.returncode, without_reports.stdout, without_reports.stderr),
            (0, "", ""),
        )
        self.assertTrue(stamp.exists())

        stamp.unlink()
        _ = self.create_instance("unit-abc")
        with_reports = self.run_prompt("hello")
        self.assertEqual(with_reports.returncode, 0, with_reports.stderr)
        self.assertNotEqual(with_reports.stdout, "")
        self.assertTrue(stamp.exists())

    def test_non_typed_prompts_do_not_record_alert_stamp(self) -> None:
        stamp = self.escalate_root / "typed"
        peer = self.run_prompt(cross_session("natedev", "continue"))
        self.assertEqual((peer.returncode, peer.stderr), (0, ""))
        notice = self.run_prompt("<task-notification>done</task-notification>")
        self.assertEqual((notice.returncode, notice.stderr), (0, ""))
        _ = self.create_instance("unit-abc", sender="unit-abc")
        scheduled = self.run_prompt(cross_session("unit-abc", "update"))
        self.assertEqual((scheduled.returncode, scheduled.stderr), (0, ""))
        self.assertFalse(stamp.exists())

    def test_typed_prompt_in_a_showrunner_or_unit_director_records_activity(self) -> None:
        self.environment["HERDR_PANE_ID"] = "w0:p6"
        self.record_activity()
        _ = self.create_instance(self.showrunner_timer("demo"))
        self.assertEqual(self.run_prompt("hello").returncode, 0)
        expected = [["active", "--source", "UserTypedPrompt", "--session-id", SESSION,
                     "--pane-id", "w0:p6", "--prompt-hash", hashlib.sha256(b"hello").hexdigest()]]
        self.assertEqual(self.activity_calls(1), expected)
        self.activity_log.unlink()
        _ = (self.notifier_root / self.showrunner_timer("demo") / "conf").write_text("TARGET=session:other\nEVERY=5\nCOMMAND=report\n")
        owner = fixture_member("showrunner", name="unit-director")
        _ = staff.set_run(owner.id, staff.OpenRun(self.root / "run-1"))
        self.assertEqual(self.run_prompt("hello", extra={"session_id": owner.current_session}).returncode, 0)
        expected[0][4] = owner.current_session
        self.assertEqual(self.activity_calls(1), expected)

    def test_other_sessions_record_only_typed_activity(self) -> None:
        self.record_activity()
        for prompt in (cross_session("natedev", "continue"), "<task-notification>done</task-notification>"):
            other = self.run_prompt(prompt)
            self.assertEqual((other.returncode, other.stderr), (0, ""))
        plain = self.run_prompt("hello")
        self.assertEqual((plain.returncode, plain.stderr), (0, ""))
        self.assertEqual([call[2] for call in self.activity_calls(1)], ["UserTypedPrompt"])
        _ = self.create_instance(self.showrunner_timer("demo"))
        for prompt in (cross_session("natedev", "continue"), "<task-notification>done</task-notification>",
                       "<system-reminder>hook output</system-reminder>"):
            self.assertEqual(self.run_prompt(prompt).returncode, 0)
        _ = self.create_instance("unit-scheduled", sender="unit-scheduled")
        self.assertEqual(self.run_prompt(cross_session("unit-scheduled", "update")).returncode, 0)
        # Record ignored sources without treating them as user activity.
        self.assertEqual(self.run_prompt("hello").returncode, 0)
        calls = self.activity_calls(6)
        self.assertCountEqual([call[2] for call in calls],
                              ["UserTypedPrompt", "PeerPrompt", "HarnessNotice", "HarnessNotice", "ScriptPrompt",
                               "UserTypedPrompt"])
        self.assertTrue(all(call[4] == SESSION for call in calls))

    def test_only_the_users_own_prompt_ends_auto_silence(self) -> None:
        """A mover's resume prompt, a pane typed by session_pane.py and Claude Code's notices are not the user."""
        self.record_activity()
        _ = self.create_instance(self.showrunner_timer("demo"))
        pane = "w1:p7"
        self.environment["HERDR_PANE_ID"] = pane
        resume = ("You are now messaging-unit in production demo (doc demo.md), under the showrunner. "
                  "Paused 03:10; resumed 03:12. This was an account move, not a stop. Continue where you stopped.")
        relay = "From the user (via the showrunner): go on"
        with patch.dict(os.environ, {"CONVERSATION_PAUSE_STATE_DIR": str(self.pause_root),
                                     "HERDR_BIN": shutil.which("true") or "/bin/true"}), \
                patch.object(pane_reader.HerdrReader, "panes", return_value=[{
                    "pane_id": pane, "workspace_id": "w1", "session_id": SESSION}]), \
                patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {
                    "shell_pid": 998041, "foreground_process_group_id": 998042,
                    "foreground_processes": [{"pid": 998042, "argv": ["claude"]}]}}), \
                patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(SESSION), "fixture-start", {})), \
                patch.object(herdr.Herdr, "composer", return_value=herdr.ComposerInput("")):
            conversation_pause.record_scheduled_prompts(
                SESSION, (conversation_pause.ScheduledTaskPrompt("resume", resume, False),))
            with patch.object(herdr.Herdr, "prompt") as transmitted:
                session_pane.type_place(Place("demo", pane), relay, target=SESSION)
            transmitted.assert_called_once_with(pane, script_prompt(relay), target=SESSION)
            generated = cast(str, transmitted.call_args.args[1])
        for prompt in (resume, generated, cross_session("natedev", "continue"), IDLE_NOTICE):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.run_prompt(prompt).returncode, 0)
        # Raw user input remains typed input without the script envelope.
        self.assertEqual(self.run_prompt(relay, extra_env={"HERDR_PANE_ID": "w1:p8"}).returncode, 0)
        calls = self.activity_calls(5)
        self.assertCountEqual([call[2] for call in calls],
                              ["ScriptPrompt", "ScriptPrompt", "PeerPrompt", "HarnessNotice", "UserTypedPrompt"])
        self.assertTrue(all(call[4] == SESSION for call in calls))

    def test_wrapped_resume_prompt_records_script_activity_without_a_typed_stamp(self) -> None:
        self.record_activity()
        instance = self.create_instance(self.showrunner_timer("demo"))
        resume = script_prompt("You were stopped and resumed because unit watchdog recovery.\nContinue where you stopped.")
        for closing in ('</pasted_content id="7d9f">', '</pasted_content>'):
            with self.subTest(closing=closing):
                prompt = f'\n\n<pasted_content id="7d9f">\n{resume}\n{closing}\n'
                result = self.run_prompt(prompt)
                self.assert_holds_only(result)
                self.assertFalse((self.escalate_root / "typed").exists())
                self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertEqual([call[2] for call in self.activity_calls(2)], ["ScriptPrompt", "ScriptPrompt"])

    def test_wrapped_script_with_literal_paste_tags_records_script_activity(self) -> None:
        self.record_activity()
        instance = self.create_instance(self.showrunner_timer("demo"))
        for token in ("<pasted_content>", "</pasted_content>"):
            for closing in ('</pasted_content id="outer">', '</pasted_content>'):
                with self.subTest(token=token, closing=closing):
                    script = script_prompt(f"Continue reviewing the literal `{token}` token.\n")
                    prompt = f'<pasted_content id="outer">\n{script}\n{closing}'
                    result = self.run_prompt(prompt)
                    self.assert_holds_only(result)
                    self.assertFalse((self.escalate_root / "typed").exists())
                    self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertEqual([call[2] for call in self.activity_calls(4)], ["ScriptPrompt"] * 4)

    def test_two_pasted_script_envelopes_record_typed_activity(self) -> None:
        self.record_activity()
        instance = self.create_instance(self.showrunner_timer("demo"))
        script = script_prompt("Continue where you stopped.")
        prompt = (f'<pasted_content id="one">{script}</pasted_content>'
                  + f'<pasted_content id="two">{script}</pasted_content>')
        result = self.run_prompt(prompt)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertTrue((self.escalate_root / "typed").exists())
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))
        self.assertEqual([call[2] for call in self.activity_calls(1)], ["UserTypedPrompt"])

    def test_user_pastes_and_text_around_a_script_paste_record_typed_activity(self) -> None:
        self.record_activity()
        _ = self.create_instance(self.showrunner_timer("demo"))
        wrapped = f'<pasted_content id="one">{script_prompt("Continue where you stopped.")}</pasted_content>'
        prompts = (
            '<pasted_content id="one">Please explain this code.</pasted_content>',
            f"Explain this: {wrapped}",
            f"{wrapped} Explain this.",
            f'{wrapped}<pasted_content id="two">Explain this.</pasted_content>',
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                result = self.run_prompt(prompt)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertTrue((self.escalate_root / "typed").exists())
        self.assertEqual([call[2] for call in self.activity_calls(len(prompts))],
                         ["UserTypedPrompt"] * len(prompts))

    def test_wrapped_recorded_script_consumes_its_inner_text_evidence_once(self) -> None:
        self.record_activity()
        _ = self.create_instance(self.showrunner_timer("demo"))
        with patch.dict(os.environ, self.environment, clear=True):
            script_prompts.record(f"session:{SESSION}", "/resume")
        prompt = '<pasted_content id="one">\n/resume\n</pasted_content id="one">'
        first = self.run_prompt(prompt)
        self.assert_holds_only(first)
        self.assertFalse((self.escalate_root / "typed").exists())
        # Each detached call appends when it runs; wait for the first before the second hook starts.
        self.assertEqual([call[2] for call in self.activity_calls(1)], ["ScriptPrompt"])
        second = self.run_prompt(prompt)
        self.assertEqual((second.returncode, second.stderr), (0, ""))
        self.assertTrue((self.escalate_root / "typed").exists())
        self.assertEqual([call[2] for call in self.activity_calls(2)], ["ScriptPrompt", "UserTypedPrompt"])

    def test_typed_stamp_failure_does_not_skip_report_pause(self) -> None:
        _ = self.escalate_root.write_text("not a directory")
        instance = self.create_instance("unit-abc")
        result = self.run_prompt("hello")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertTrue(result.stderr.startswith("conversation-pause: typed stamp:"))
        reply = cast(dict[str, object], json.loads(result.stdout))
        self.assertEqual(
            reply["systemMessage"],
            f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_typed_input_moves_the_producer_batch_time(self) -> None:
        producer = fixture_member("producer", name="planner", runtime_id=fixture_runtime_id("batch-producer"))
        key = review_hold.ProducerBatchKey(str(producer.id))
        config = self.root / "batch-config"
        _ = write_config_fixture(config / "send.conf", "producer_batch_minutes=1")
        binaries = self.root / "bin"
        binaries.mkdir(exist_ok=True)
        for command in ("systemd-run", "systemctl"):
            runner = binaries / command
            _ = runner.write_text("#!/bin/sh\nexit 0\n")
            runner.chmod(0o755)
        self.environment.update({
            "CONF_DIR": str(config),
            "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", ""),
        })
        def prompt_at(text: str, at: int) -> subprocess.CompletedProcess[str]:
            environment = {**self.environment, "CONVERSATION_PAUSE_HOOK_BUDGET": "0",
                           "CONVERSATION_PAUSE_NOW_EPOCH": str(at)}
            payload = json.dumps({"session_id": producer.current_session, "prompt": text})
            return self.execute_script(PROMPT_HOOK, [], environment, payload)

        with (patch.dict(os.environ, self.environment), patch.object(review_hold, "time", return_value=110),
              use_local_timer()):
            before_group = prompt_at("Review the plan.", 100)
            self.assertEqual((before_group.returncode, before_group.stderr), (0, ""), before_group.stderr)
            first = review_hold.ReviewMessage("impl", 110, "Report after the first prompt.")
            release = review_hold.keep_producer_message(key, first, urgent=False)
            self.assertEqual(release, review_hold.ProducerReleaseTime(170))

            typed = prompt_at("Check the next item.", 140)
            self.assertEqual((typed.returncode, typed.stderr), (0, ""), typed.stderr)
            peer = prompt_at(cross_session("impl", "A peer prompt."), 160)
            self.assertEqual((peer.returncode, peer.stdout, peer.stderr), (0, "", ""))

            with review_hold.pause_lock(producer.id):
                self.assertIs(review_hold.reserve_producer_batch(key, 170), review_hold.NoProducerBatch.EMPTY)
                self.assertIs(review_hold.reserve_producer_batch(key, 199), review_hold.NoProducerBatch.EMPTY)
                batch = review_hold.reserve_producer_batch(key, 200)
            assert isinstance(batch, review_hold.ProducerBatch)
            self.assertEqual(batch.messages, (first,))

    def test_typed_showrunner_prompt_pauses_reports_once(self) -> None:
        instance = self.create_instance(self.showrunner_timer("demo"))
        first = self.parsed_reply(self.run_prompt("hello", now=100))
        self.assertEqual(first, {
            "systemMessage": (
                f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}"
            ),
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": PAUSE_CONTEXT + "\n\n" + HOLDS_CONTEXT,
            },
        })
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))
        self.assertFalse((self.showrunner_root / "footers-off").exists())
        self.assertEqual(self.record(), {
            "session_id": SESSION,
            "instances": [self.showrunner_timer("demo")],
            "phase": {"kind": "replying", "user_wrote_at": 100},
        })
        calls_after_first = self.calls(self.notifier_log)

        second = self.run_prompt("another thought", now=120)
        self.assert_holds_only(second)
        self.assertEqual(self.calls(self.notifier_log), calls_after_first)
        phase = cast(dict[str, object], self.record()["phase"])
        self.assertEqual(
            phase,
            {"kind": "replying", "user_wrote_at": 120},
        )

    def test_report_names_for_unit_and_other_instances(self) -> None:
        for name, words in (
            ("unit-abc", "status reports"),
            ("unit-abc", "status reports"),
            ("report-nightly", "report-nightly"),
        ):
            with self.subTest(name=name):
                instance = self.create_instance(name)
                reply = self.parsed_reply(self.run_prompt("hello"))
                self.assertEqual(
                    reply["systemMessage"],
                    f"Automatic updates paused while we talk: {words}. {RETURN_SCHEDULE}",
                )
                (self.pause_root / f"{SESSION}.json").unlink()
                (instance / "conf").unlink()
                (instance / "state").unlink()
                instance.rmdir()
                watcher = self.notifier_root / "conversation-pause"
                if watcher.exists():
                    for child in watcher.iterdir():
                        child.unlink()
                    watcher.rmdir()

    def test_stopped_other_session_and_run_instances_are_untouched(self) -> None:
        stopped = self.create_instance("unit-stopped", enabled=False)
        other = self.create_instance("unit-other", session_id="other")
        run_only = self.create_instance("job", run="/bin/true")
        result = self.run_prompt("hello")
        self.assert_holds_only(result)
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        self.assertTrue((stopped / "state").read_text().startswith("ENABLED=0\n"))
        self.assertTrue((other / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((run_only / "state").read_text().startswith("ENABLED=1\n"))
        resumed = self.run_cli("resume")
        self.assertEqual(resumed.stdout, "nothing was paused\n")
        self.assertTrue((stopped / "state").read_text().startswith("ENABLED=0\n"))

    def test_a_stopped_showrunner_timer_is_never_recorded_or_resumed(self) -> None:
        # A production on demand keeps its showrunner timer stopped. The pause has nothing to stop,
        # so it writes no record, and a resume leaves the timer stopped.
        showrunner = self.create_instance(self.showrunner_timer("show"), enabled=False)
        result = self.run_prompt("hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        _ = self.run_cli("resume")
        self.assertTrue((showrunner / "state").read_text().startswith("ENABLED=0\n"))

    def test_existing_pause_adds_a_report_that_was_turned_on_later(self) -> None:
        first = self.create_instance("unit-abc")
        _ = self.parsed_reply(self.run_prompt("first", now=100))
        later = self.create_instance("report-nightly")
        reply = self.parsed_reply(self.run_prompt("second", now=120))
        self.assertEqual(
            reply["systemMessage"],
            f"Automatic updates paused while we talk: report-nightly. {RETURN_SCHEDULE}",
        )
        self.assertEqual(
            self.record()["instances"], ["unit-abc", "report-nightly"]
        )
        self.assertTrue((first / "state").read_text().startswith("ENABLED=0\n"))
        self.assertTrue((later / "state").read_text().startswith("ENABLED=0\n"))

    def test_failed_watcher_creation_stops_nothing_and_writes_no_record(self) -> None:
        instance = self.create_instance("unit-abc")
        result = self.run_prompt("hello", extra_env={"FAIL_NEW": "1"})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        self.assertEqual(
            [call[:2] for call in self.calls(self.notifier_log)],
            [["new", "conversation-pause"]],
        )

    def test_half_created_watcher_is_replaced_before_report_stop(self) -> None:
        watcher = self.notifier_root / "conversation-pause"
        watcher.mkdir()
        _ = (watcher / "conf").write_text("EVERY=1\nRUN=tick\n")
        instance = self.create_instance("unit-abc")
        result = self.run_prompt("hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [call[:2] for call in self.calls(self.notifier_log)[:3]],
            [
                ["remove", "conversation-pause"],
                ["new", "conversation-pause"],
                ["pause", "unit-abc"],
            ],
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))
        self.assertTrue((self.pause_root / f"{SESSION}.json").exists())

    def test_half_created_watcher_replacement_failure_stops_nothing(self) -> None:
        watcher = self.notifier_root / "conversation-pause"
        watcher.mkdir()
        _ = (watcher / "conf").write_text("EVERY=1\nRUN=tick\n")
        instance = self.create_instance("unit-abc")
        result = self.run_prompt("hello", extra_env={"FAIL_NEW": "1"})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertEqual(
            [call[:2] for call in self.calls(self.notifier_log)],
            [["remove", "conversation-pause"], ["new", "conversation-pause"]],
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_disabled_watcher_is_resumed_before_report_stop(self) -> None:
        watcher = self.create_instance("conversation-pause", run="tick", enabled=False)
        instance = self.create_instance("unit-abc")
        result = self.run_prompt("hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [call[:2] for call in self.calls(self.notifier_log)[:2]],
            [["resume", "conversation-pause"], ["pause", "unit-abc"]],
        )
        self.assertTrue((watcher / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_failed_report_stop_is_removed_from_record_and_retried(self) -> None:
        failed = self.create_instance("unit-alpha")
        stopped = self.create_instance("unit-beta")
        first = self.run_prompt(
            "hello", extra_env={"FAIL_STOP_FOR": "unit-alpha"}
        )
        self.assertEqual(first.returncode, 0)
        self.assertEqual(first.stdout, "")
        self.assertEqual(len(first.stderr.splitlines()), 1)
        self.assertIn("unit-alpha", first.stderr)
        self.assertEqual(self.record()["instances"], ["unit-beta"])
        self.assertTrue((failed / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((stopped / "state").read_text().startswith("ENABLED=0\n"))

        second = self.run_prompt("again", now=NOW + 1)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            self.record()["instances"], ["unit-beta", "unit-alpha"]
        )
        self.assertTrue((failed / "state").read_text().startswith("ENABLED=0\n"))

    def test_listed_enabled_report_is_stopped_again(self) -> None:
        instance = self.create_instance("unit-abc", enabled=True)
        _ = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            {"kind": "replying", "user_wrote_at": 100},
            instances=("unit-abc",),
        )
        result = self.run_prompt("again", now=120)
        self.assert_holds_only(result)
        self.assertIn(["pause", "unit-abc"], self.calls(self.notifier_log))
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))
        self.assertEqual(self.record()["instances"], ["unit-abc"])

    def test_resume_after_failed_stop_restores_only_recorded_report(self) -> None:
        failed = self.create_instance("unit-alpha")
        stopped = self.create_instance("unit-beta")
        first = self.run_prompt(
            "hello", extra_env={"FAIL_STOP_FOR": "unit-alpha"}
        )
        self.assertEqual(first.returncode, 0)
        self.assertEqual(self.record()["instances"], ["unit-beta"])
        self.notifier_log.unlink()

        resumed = self.run_cli("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.calls(self.notifier_log), [["unpause", "unit-beta"]])
        self.assertTrue((failed / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((stopped / "state").read_text().startswith("ENABLED=1\n"))

    def test_peer_message_does_not_pause_a_unit_director(self) -> None:
        instance = self.create_instance("unit-abc")
        result = self.run_prompt(cross_session("natedev", "continue"))
        self.assert_holds_only(result)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_the_sessions_own_tick_does_not_pause_it(self) -> None:
        # A review unit's hourly health tick, from its own notifier instance.
        instance = self.create_instance("review-health", sender="review-health")
        result = self.run_prompt(cross_session("review-health", "/review:health"))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_peer_prompt_does_not_pause_a_showrunner_session(self) -> None:
        instance = self.create_instance(self.showrunner_timer("demo"))
        result = self.run_prompt(cross_session("natedev", "continue"))
        self.assert_holds_only(result)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_pasted_content_prompt_pauses_reports(self) -> None:
        instance = self.create_instance("unit-abc")
        prompt = (
            '<pasted_content id="one">display: flex</pasted_content id="one">\n'
            "why does this not center?"
        )

        reply = self.parsed_reply(self.run_prompt(prompt))

        self.assertEqual(
            reply["systemMessage"],
            f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_arbitrary_tag_opened_prompt_pauses_reports(self) -> None:
        instance = self.create_instance("unit-abc")

        reply = self.parsed_reply(self.run_prompt("<div> why"))

        self.assertEqual(
            reply["systemMessage"],
            f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_task_notification_and_system_reminder_do_not_pause_reports(self) -> None:
        instance = self.create_instance("unit-abc")
        for prompt in (
            "<task-notification>done</task-notification>",
            "<system-reminder>remember</system-reminder>",
        ):
            with self.subTest(prompt=prompt):
                result = self.run_prompt(prompt)
                self.assert_holds_only(result)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        self.assertFalse((self.escalate_root / "typed").exists())

    def test_subagent_hand_back_does_not_pause_reports(self) -> None:
        instance = self.create_instance(self.showrunner_timer("demo"))
        hand_back = (
            '<agent-message from="a715bbb613f1bc07c">\n'
            "[Subagent hand-back] fixed the recorder</agent-message>"
        )
        for prompt in (hand_back, f"Another Claude session sent a message:\n{hand_back}"):
            with self.subTest(prompt=prompt):
                result = self.run_prompt(prompt)
                self.assert_holds_only(result)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        self.assertFalse((self.escalate_root / "typed").exists())

    def test_recorded_scheduled_prompt_does_not_pause_but_different_prompt_does(self) -> None:
        self.record_activity()
        instance = self.create_instance(self.showrunner_timer("demo"))
        recorded = self.run_stop(
            extra={"session_crons": [scheduled_wakeup("  recurring status  ")]}
        )
        self.assertEqual(
            (recorded.returncode, recorded.stdout, recorded.stderr), (0, "", "")
        )

        for arrival in (1, 2):
            with self.subTest(recurring_arrival=arrival):
                scheduled = self.run_prompt("recurring status")
                self.assert_holds_only(scheduled)
                self.assertEqual(self.scheduled_prompts(), ["  recurring status  "])

        prompt = (
            "P7 ETA 07:00 EST is due. If the Phase 7 landing notice is not sent, "
            "send hana a new ETA with what slowed it."
        )
        tasks = [scheduled_wakeup(prompt, task_id=task_id, recurring=False)
                 for task_id in ("first-eta", "3aabfc24")]
        recorded = self.run_stop(extra={"session_crons": tasks})
        self.assertEqual((recorded.returncode, recorded.stdout, recorded.stderr), (0, "", ""))
        for arrival in (1, 2):
            with self.subTest(one_shot_arrival=arrival):
                scheduled = self.run_prompt(prompt)
                self.assert_holds_only(scheduled)
                if arrival == 1:
                    self.assertEqual(json.loads(self.scheduled_prompts_path().read_text()), [
                        {"id": "3aabfc24", "prompt": prompt, "recurring": False}])
                    stopped = self.run_stop(extra={"session_crons": [
                        scheduled_wakeup("a new task", task_id="new-task")]})
                    self.assertEqual((stopped.returncode, stopped.stdout, stopped.stderr), (0, "", ""))
                    self.assertEqual(self.scheduled_prompts(), ["a new task", prompt])
                else:
                    self.assertEqual(self.scheduled_prompts(), ["a new task"])
        self.assertEqual([call[2] for call in self.activity_calls(4)], ["ScriptPrompt"] * 4)

        rows = (
            (False, ("check build B", "check build A"), ["check build… [+40 chars]"], 6),
            (True, ("check build B", "check build A", "check build B"),
             ["check build… [+40 chars]", "check build B"], 9),
        )
        for recurring_b, arrivals, remaining_after_b, activity_count in rows:
            with self.subTest(recurring_b=recurring_b):
                recorded = self.run_stop(extra={"session_crons": [
                    scheduled_wakeup("check build… [+40 chars]", task_id="build-a", recurring=False),
                    scheduled_wakeup("check build B", task_id="build-b", recurring=recurring_b),
                ]})
                self.assertEqual((recorded.returncode, recorded.stdout, recorded.stderr), (0, "", ""))
                for arrival, prompt in enumerate(arrivals):
                    with self.subTest(overlapping_prompt=prompt, arrival=arrival):
                        scheduled = self.run_prompt(prompt)
                        self.assert_holds_only(scheduled)
                        if arrival == 0:
                            self.assertEqual(self.scheduled_prompts(), remaining_after_b)
                self.assertEqual([call[2] for call in self.activity_calls(activity_count)],
                                 ["ScriptPrompt"] * activity_count)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.escalate_root / "typed").exists())
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

        typed = self.parsed_reply(self.run_prompt("a different thought"))
        self.assertEqual(
            typed["systemMessage"],
            f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
        )
        self.assertTrue((self.escalate_root / "typed").exists())
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_clipped_scheduled_prompt_matches_by_prefix(self) -> None:
        instance = self.create_instance("unit-abc")
        recorded = self.run_stop(extra={
            "session_crons": [
                scheduled_wakeup("summarize this long plan… [+240 chars]")
            ]
        })
        self.assertEqual(recorded.returncode, 0, recorded.stderr)

        scheduled = self.run_prompt(
            "summarize this long plan and include the unresolved decisions"
        )

        self.assert_holds_only(scheduled)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.escalate_root / "typed").exists())
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_scheduled_notice_agent_and_typed_slash_prompts(self) -> None:
        instance = self.create_instance(
            "unit-abc", sender="unit-abc"
        )
        scheduled = self.run_prompt(cross_session("unit-abc", "/unit:report"))
        self.assert_holds_only(scheduled)
        notice = self.run_prompt("<task-notification>done</task-notification>")
        self.assert_holds_only(notice)
        agent = self.run_prompt("hello", extra={"agent_id": "a1"})
        self.assertEqual((agent.returncode, agent.stdout, agent.stderr), (0, "", ""))
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

        slash = self.parsed_reply(self.run_prompt("/unit:report"))
        self.assertEqual(
            slash["systemMessage"],
            f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_session_without_reports_has_no_record_or_output(self) -> None:
        result = self.run_prompt("hello")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_message_arrived_uses_named_reply_variants(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            no_reply = conversation_pause.message_arrived(
                SESSION, conversation_pause.PromptSource.TYPED, "hello", 100
            )
            self.assertIsInstance(no_reply, conversation_pause.NoReply)

            _ = self.create_instance("unit-abc")
            shown = conversation_pause.message_arrived(
                SESSION, conversation_pause.PromptSource.TYPED, "hello", 110
            )
            self.assertIsInstance(shown, conversation_pause.ShownToUser)

            _ = self.write_record(
                asked_read(100, 1),
                instances=("unit-abc",),
            )
            context = conversation_pause.message_arrived(
                SESSION, conversation_pause.PromptSource.TYPED, "later", 120
            )
            self.assertIsInstance(context, conversation_pause.ContextOnly)

    def test_cli_resume_skips_missing_instance_and_deletes_record(self) -> None:
        instance = self.create_instance(self.showrunner_timer("demo"), enabled=False, paused=True)
        record_path = self.write_record(
            {"kind": "replying", "user_wrote_at": 1},
            instances=(self.showrunner_timer("demo"), "unit-gone"), scheduled=False,
        )
        result = self.run_cli("resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "automatic updates on: status reports\n")
        self.assertEqual(self.calls(self.notifier_log), [["unpause", self.showrunner_timer("demo")]])
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse(record_path.exists())

    def test_cli_uses_the_thread_of_a_codex_session(self) -> None:
        thread = fixture_member("showrunner", name="codex").current_session
        _ = self.create_instance(self.showrunner_timer("demo"), enabled=False, paused=True)
        record_path = self.write_record({"kind": "replying", "user_wrote_at": 1},
                                        instances=(self.showrunner_timer("demo"),), session_id=thread, scheduled=False)
        for action, words in (("status", "paused: "), ("keep", "automatic updates stay off"),
                              ("resume", "automatic updates on: status reports")):
            with self.subTest(action=action):
                result = self.run_cli(action, session_id="", extra_env={"CODEX_THREAD_ID": thread})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(words, result.stdout)
        self.assertFalse(record_path.exists())

    def test_a_timer_stopped_during_the_pause_stay_stopped_at_resume(self) -> None:
        reports = self.create_instance(self.showrunner_timer("demo"))
        unit_report = self.create_instance("unit-abc")
        _ = self.run_prompt("hello", now=100)
        # The showrunner stops its reports on purpose while the user talks.
        self.set_enabled(reports, False)

        result = self.run_cli("resume")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "automatic updates on: status reports\n")
        self.assertTrue((unit_report / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((reports / "state").read_text().startswith("ENABLED=0\n"))
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_a_timer_stopped_before_the_pause_stay_stopped_at_resume(self) -> None:
        reports = self.create_instance(self.showrunner_timer("demo"), enabled=False)
        unit_report = self.create_instance("unit-abc")
        _ = self.run_prompt("hello", now=100)
        self.assertEqual(self.record()["instances"], ["unit-abc"])

        result = self.run_cli("resume")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "automatic updates on: status reports\n")
        self.assertTrue((unit_report / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((reports / "state").read_text().startswith("ENABLED=0\n"))

    def test_the_timeout_return_leaves_what_was_stopped_during_the_pause(self) -> None:
        reports = self.create_instance(self.showrunner_timer("demo"), enabled=False)
        unit_report = self.create_instance("unit-abc", enabled=False, paused=True)
        _ = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            asked_read(100, 1), instances=(self.showrunner_timer("demo"), "unit-abc"),
        )

        tick = self.run_cli("tick", now=400)

        self.assertEqual(tick.returncode, 0, tick.stderr)
        self.assertEqual(self.record()["phase"], {"kind": "returned", "returned_at": 400})
        self.assertTrue((unit_report / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((reports / "state").read_text().startswith("ENABLED=0\n"))

    def test_a_tick_drops_what_was_stopped_by_hand_from_the_pause_record(self) -> None:
        reports = self.create_instance(self.showrunner_timer("demo"))
        _ = self.create_instance("unit-abc")
        _ = self.create_instance("conversation-pause", run="tick")
        _ = self.run_prompt("hello", now=100)
        self.set_enabled(reports, False)

        tick = self.run_cli("tick", now=150)

        self.assertEqual(tick.returncode, 0, tick.stderr)
        self.assertEqual(self.record()["instances"], ["unit-abc"])

    def test_a_record_from_before_the_pause_marks_restarts_nothing(self) -> None:
        # Records written before `notifier.sh pause` existed name timers stopped with no mark;
        # nothing tells them from ones stopped on purpose.
        instance = self.create_instance(self.showrunner_timer("demo"), enabled=False)
        record_path = self.write_record(
            {"kind": "replying", "user_wrote_at": 1}, instances=(self.showrunner_timer("demo"),),
        )

        result = self.run_cli("resume")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))
        self.assertFalse(record_path.exists())

    def test_resume_verb_keeps_only_failed_items_for_retry(self) -> None:
        failed = self.create_instance("unit-alpha", enabled=False, paused=True)
        restored = self.create_instance("unit-beta", enabled=False, paused=True)
        _ = self.write_record(
            {"kind": "replying", "user_wrote_at": 100},
            instances=(failed.name, restored.name),
        )
        first = self.run_cli(
            "resume", extra_env={"FAIL_RESUME_FOR": failed.name}
        )
        self.assertEqual((first.returncode, first.stdout), (1, ""))
        self.assertEqual(len(first.stderr.splitlines()), 1)
        self.assertIn(f"failed to resume: {failed.name}", first.stderr)
        self.assertEqual(self.record(), {
            "session_id": SESSION,
            "instances": [failed.name],
            "phase": {"kind": "replying", "user_wrote_at": 100},
        })
        self.assertTrue((failed / "state").read_text().startswith("ENABLED=0\n"))
        self.assertTrue((restored / "state").read_text().startswith("ENABLED=1\n"))

        second = self.run_cli("resume")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout, "automatic updates on: status reports\n")
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        calls = self.calls(self.notifier_log)
        self.assertEqual(calls.count(["unpause", failed.name]), 2)
        self.assertEqual(calls.count(["unpause", restored.name]), 1)

    def test_cli_status_and_keep(self) -> None:
        self.assertEqual(self.run_cli("status").stdout, "not paused\n")
        _ = self.write_record(
            {"kind": "replying", "user_wrote_at": 1},
            instances=("unit-abc", self.showrunner_timer("demo")),
        )
        self.assertEqual(
            self.run_cli("status").stdout,
            "paused: status reports (replying)\n",
        )
        kept = self.run_cli("keep")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertEqual(kept.stdout, "automatic updates stay off\n")
        self.assertEqual(self.record()["phase"], {"kind": "kept_off"})

    def test_cli_usage_and_session_requirements(self) -> None:
        bad = self.run_cli("other")
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(
            bad.stderr,
            "usage: conversation_pause.py status|resume|keep|tick\n",
        )
        for action in ("status", "resume", "keep"):
            with self.subTest(action=action):
                result = self.run_cli(action, session_id="")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "no session\n")

    def test_stop_hook_sets_quiet_time_once(self) -> None:
        _ = self.write_record(
            {"kind": "replying", "user_wrote_at": 50},
            instances=("unit-abc",),
        )
        first = self.run_stop(now=100)
        self.assertEqual((first.returncode, first.stdout, first.stderr), (0, "", ""))
        self.assertEqual(
            self.record()["phase"],
            {"kind": "quiet", "user_wrote_at": 50, "reply_ended_at": 100},
        )
        second = self.run_stop(now=200)
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, "", ""))
        self.assertEqual(
            self.record()["phase"],
            {"kind": "quiet", "user_wrote_at": 50, "reply_ended_at": 100},
        )

    def test_stop_hook_skips_absent_record_and_agent_payload(self) -> None:
        absent = self.run_stop()
        self.assertEqual((absent.returncode, absent.stdout, absent.stderr), (0, "", ""))
        self.assertFalse(self.pause_root.exists())
        _ = self.write_record(
            {"kind": "replying", "user_wrote_at": 50}
        )
        before = self.record()
        agent = self.run_stop(extra={"agent_id": "a1"})
        self.assertEqual((agent.returncode, agent.stdout, agent.stderr), (0, "", ""))
        self.assertEqual(self.record(), before)

    def test_stop_hook_records_scheduled_prompts_without_pause_record(self) -> None:
        path = self.scheduled_prompts_path()
        path.parent.mkdir(parents=True)
        _ = path.write_text(json.dumps(["an old scheduled prompt"]))
        result = self.run_stop(extra={
            "session_crons": [
                scheduled_wakeup("first scheduled prompt"),
                scheduled_wakeup("second scheduled prompt", task_id="scheduled-2"),
            ]
        })

        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(
            self.scheduled_prompts(),
            ["first scheduled prompt", "second scheduled prompt"],
        )
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_stop_hook_active_event_still_records_scheduled_prompts(self) -> None:
        result = self.run_stop(extra={
            "stop_hook_active": True,
            "session_crons": [scheduled_wakeup("scheduled while stop hook is active")],
        })

        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(
            self.scheduled_prompts(), ["scheduled while stop hook is active"]
        )
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_stop_hook_empty_scheduled_list_removes_recorded_prompts(self) -> None:
        created = self.run_stop(extra={
            "session_crons": [scheduled_wakeup("scheduled prompt")]
        })
        self.assertEqual(created.returncode, 0, created.stderr)
        path = self.scheduled_prompts_path()
        self.assertTrue(path.exists())

        removed = self.run_stop(extra={"session_crons": []})

        self.assertEqual((removed.returncode, removed.stdout, removed.stderr), (0, "", ""))
        self.assertFalse(path.exists())

    def test_stop_payload_without_scheduled_list_leaves_recorded_prompts(self) -> None:
        created = self.run_stop(extra={
            "session_crons": [scheduled_wakeup("scheduled prompt")]
        })
        self.assertEqual(created.returncode, 0, created.stderr)

        unchanged = self.run_stop()

        self.assertEqual(
            (unchanged.returncode, unchanged.stdout, unchanged.stderr), (0, "", "")
        )
        self.assertEqual(self.scheduled_prompts(), ["scheduled prompt"])

    def test_tick_and_status_ignore_scheduled_prompt_files(self) -> None:
        recorded = self.run_stop(extra={
            "session_crons": [scheduled_wakeup("scheduled prompt")]
        })
        self.assertEqual(recorded.returncode, 0, recorded.stderr)

        status = self.run_cli("status")
        tick = self.run_cli("tick")

        self.assertEqual((status.returncode, status.stdout, status.stderr), (0, "not paused\n", ""))
        self.assertEqual((tick.returncode, tick.stdout, tick.stderr), (0, "", ""))
        self.assertEqual(self.calls(self.sessions_log), [])
        self.assertTrue(self.scheduled_prompts_path().exists())

    def test_tick_removes_scheduled_prompts_older_than_eight_days(self) -> None:
        recorded = self.run_stop(extra={
            "session_crons": [scheduled_wakeup("expired scheduled prompt")]
        })
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        path = self.scheduled_prompts_path()
        expired_at = NOW - conversation_pause.SCHEDULED_PROMPT_RETENTION_SECONDS - 1
        os.utime(path, (expired_at, expired_at))

        tick = self.run_cli("tick", now=NOW)

        self.assertEqual((tick.returncode, tick.stdout, tick.stderr), (0, "", ""))
        self.assertFalse(path.exists())

    def test_stop_hook_active_event_does_not_count_reply_twice(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        _ = self.write_record(
            asked_read(100, 0),
            instances=(instance.name,),
        )

        first = self.run_stop(now=110)
        repeated = self.run_stop(now=120, extra={"stop_hook_active": True})

        self.assertEqual((first.returncode, first.stdout, first.stderr), (0, "", ""))
        self.assertEqual(
            (repeated.returncode, repeated.stdout, repeated.stderr),
            (0, "", ""),
        )
        self.assertEqual(self.record()["phase"], asked_read(100, 1))
        reply = self.parsed_reply(self.run_prompt("yes", now=130))
        self.assertEqual(
            reply["systemMessage"],
            "Automatic updates are back on: status reports.",
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))

    def test_tick_asks_nothing_when_no_paused_schedule_still_exists(self) -> None:
        path = self.write_record(
            {"kind": "quiet", "user_wrote_at": 10, "reply_ended_at": 100},
            instances=(self.showrunner_timer("example"),), scheduled=False,
        )
        result = self.run_cli("tick", now=1_000)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(path.exists())
        self.assertEqual(self.calls(self.send_log), [])

    def test_tick_waits_for_fifteen_quiet_minutes_and_sends_question_once(self) -> None:
        _ = self.write_record(
            {"kind": "quiet", "user_wrote_at": 10, "reply_ended_at": 100},
            instances=("unit-abc",),
        )
        before = self.run_cli("tick", now=999)
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(self.calls(self.send_log), [])
        self.assertEqual(
            self.record()["phase"],
            {"kind": "quiet", "user_wrote_at": 10, "reply_ended_at": 100},
        )

        at_fifteen = self.run_cli("tick", now=1_000)
        self.assertEqual(at_fifteen.returncode, 0, at_fifteen.stderr)
        self.assertEqual(self.record()["phase"], asked_not_read(1_000))
        self.assertEqual(self.calls(self.sessions_log)[-1], ["socket", f"session:{SESSION}"])
        self.assertEqual(self.calls(self.send_log), [[
            "--to", f"uds:{self.socket_path}",
            "--from", "conversation-pause",
            "--key", f"conversation-pause-{SESSION}",
            "--text", QUESTION,
        ]])
        after = self.run_cli("tick", now=1_050)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(len(self.calls(self.send_log)), 1)

    def test_tick_reads_the_thread_of_a_member_on_codex(self) -> None:
        owner = fixture_member("showrunner", name="codex-runner")
        _ = staff.set_home(owner.id, staff.SessionHome(self.root / ".codex1"))
        quiet: dict[str, object] = {"kind": "quiet", "user_wrote_at": 10, "reply_ended_at": 100}
        for observed, exists, sent in (
            (herdr.UnknownConversation("not proved"), True, 0),
            (herdr.LiveConversation("codex", (4242,)), True, 1),
            (herdr.StoppedConversation(), False, 0),
        ):
            with (self.subTest(observed=observed),
                  patch.object(herdr, "read_conversation", return_value=observed) as read):
                self.send_log.unlink(missing_ok=True)
                path = self.write_record(quiet, session_id=owner.current_session, instances=("unit-abc",))
                result = self.run_cli("tick", now=1_000, extra_env={"SESSION_RUNNING": "0"})
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(path.exists(), exists)
                calls = self.calls(self.send_log)
                self.assertEqual([call[:2] for call in calls], [["--to", f"codex:{owner.current_session}"]] * sent)
                read.assert_called_with(owner.current_session, "codex")

    def test_tick_keeps_a_pause_when_the_staff_record_cannot_be_read(self) -> None:
        path = self.write_record({"kind": "quiet", "user_wrote_at": 10, "reply_ended_at": 100}, instances=("unit-abc",))
        with patch.object(staff, "local_by_current_session", side_effect=staff.StaffUnreadable("fixture read failed")):
            result = self.run_cli("tick", now=1_000, extra_env={"SESSION_RUNNING": "0"})
        self.assertEqual(result.returncode, 0)
        self.assertIn("fixture read failed", result.stderr)
        self.assertTrue(path.exists())
        self.assertEqual(self.calls(self.send_log), [])

    def test_tick_waits_thirty_minutes_for_a_reply_that_never_ends(self) -> None:
        _ = self.write_record(
            {"kind": "replying", "user_wrote_at": 10},
            instances=("unit-abc",),
        )
        result = self.run_cli("tick", now=1_809)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(self.send_log), [])
        self.assertEqual(
            self.record()["phase"],
            {"kind": "replying", "user_wrote_at": 10},
        )

        result = self.run_cli("tick", now=1_810)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls(self.send_log)), 1)
        self.assertEqual(self.record()["phase"], asked_not_read(1_810))

    def test_queued_question_stays_pending_and_yes_restarts_replying(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        _ = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            {"kind": "question_pending", "due_at": 100},
            instances=("unit-abc",),
        )
        queued = self.run_cli("tick", now=150, extra_env={"SEND_RESULT": "QUEUED"})
        self.assertEqual(queued.returncode, 0)
        self.assertEqual(
            self.record()["phase"], {"kind": "question_pending", "due_at": 100}
        )
        self.assertEqual(len(self.calls(self.send_log)), 1)

        typed = self.run_prompt("yes", now=160)
        self.assert_holds_only(typed)
        self.assertEqual(
            self.record()["phase"], {"kind": "replying", "user_wrote_at": 160}
        )
        self.assertNotIn(["unpause", "unit-abc"], self.calls(self.notifier_log))
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_delivered_question_records_delivery_time(self) -> None:
        _ = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record({"kind": "question_pending", "due_at": 100}, instances=("unit-abc",))
        result = self.run_cli("tick", now=170)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.record()["phase"], asked_not_read(170))
        self.assertEqual(len(self.calls(self.send_log)), 1)

    def test_return_question_sender_is_recognized_when_text_changes(self) -> None:
        _ = self.write_record({"kind": "question_pending", "due_at": 100})
        changed_question = QUESTION.replace("15 minutes", "six minutes", 1)

        delivered = self.run_prompt(
            cross_session("conversation-pause", changed_question),
            now=150,
        )

        self.assertEqual(
            (delivered.returncode, delivered.stdout, delivered.stderr),
            (0, "", ""),
        )
        self.assertEqual(self.record()["phase"], asked_read(150, 0))

    def test_undelivered_question_returns_updates_after_five_minutes(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        watcher = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            {"kind": "question_pending", "due_at": 100},
            instances=("unit-abc",),
        )
        before = self.run_cli("tick", now=399, extra_env={"SEND_RESULT": "QUEUED"})
        self.assertEqual(before.returncode, 0)
        self.assertEqual(
            self.record()["phase"], {"kind": "question_pending", "due_at": 100}
        )

        due = self.run_cli("tick", now=400, extra_env={"SEND_RESULT": "QUEUED"})
        self.assertEqual(due.returncode, 0, due.stderr)
        self.assertEqual(
            self.record()["phase"], {"kind": "returned", "returned_at": 400}
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue(watcher.exists())
        self.assertEqual(len(self.calls(self.send_log)), 1)

    def test_question_changed_before_its_send_is_skipped(self) -> None:
        send = self.root / "send-rewrite.py"
        _ = send.write_text(
            """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

with Path(os.environ["SEND_LOG"]).open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
path = Path(os.environ["SECOND_RECORD"])
record = json.loads(path.read_text())
record["phase"] = {"kind": "replying", "user_wrote_at": 160}
path.write_text(json.dumps(record))
print("SENT: delivered")
"""
        )
        send.chmod(0o755)
        _ = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            {"kind": "question_pending", "due_at": 100}, session_id="a-session",
            instances=("unit-abc",),
        )
        second = self.write_record(
            {"kind": "question_pending", "due_at": 100}, session_id="b-session",
            instances=("unit-abc",),
        )
        result = self.run_cli(
            "tick",
            now=150,
            extra_env={
                "CONVERSATION_PAUSE_SEND": str(send),
                "SECOND_RECORD": str(second),
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls(self.send_log)), 1)
        self.assertEqual(
            self.record("a-session")["phase"],
            asked_not_read(150),
        )
        self.assertEqual(
            self.record("b-session")["phase"],
            {"kind": "replying", "user_wrote_at": 160},
        )

    def test_asked_yes_variants_resume(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        for prompt in ("Yes.", " y "):
            with self.subTest(prompt=prompt):
                _ = self.write_record(
                    asked_not_read(100),
                    instances=("unit-abc",),
                )
                self.set_enabled(instance, False, paused=True)
                self.notifier_log.unlink(missing_ok=True)
                question = self.run_prompt(
                    cross_session("conversation-pause", QUESTION),
                    now=105,
                )
                self.assert_holds_only(question)
                stopped = self.run_stop(now=110)
                self.assertEqual(
                    (stopped.returncode, stopped.stdout, stopped.stderr),
                    (0, "", ""),
                )
                self.assertEqual(self.record()["phase"], asked_read(100, 1))
                reply = self.parsed_reply(self.run_prompt(prompt))
                self.assertEqual(reply, {
                    "systemMessage": "Automatic updates are back on: status reports.",
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": (
                            'The user answered yes to "Return to automatic updates?". '
                            + "They are back on: status reports. Confirm it in one line. "
                            + "That yes answers only this question.\n\n"
                            + HOLDS_CONTEXT
                        ),
                    },
                })
                self.assertEqual(
                    self.calls(self.notifier_log), [["unpause", "unit-abc"]]
                )
                self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_asked_no_keeps_updates_off(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        _ = self.write_record(
            asked_read(100, 1),
            instances=("unit-abc",),
        )
        reply = self.parsed_reply(self.run_prompt("NO!"))
        self.assertEqual(reply, {
            "systemMessage": f"Automatic updates stay off. {ASK_AGAIN}",
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": NO_CONTEXT + "\n\n" + HOLDS_CONTEXT,
            },
        })
        self.assertEqual(self.record()["phase"], {"kind": "kept_off"})
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_reply_running_before_question_does_not_take_bare_answer(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        for prompt in ("yes", "no"):
            with self.subTest(prompt=prompt):
                self.set_enabled(instance, False, paused=True)
                _ = self.write_record(
                    asked_not_read(100),
                    instances=(instance.name,),
                )

                older_reply = self.run_stop(now=110)
                self.assertEqual(
                    (older_reply.returncode, older_reply.stdout, older_reply.stderr),
                    (0, "", ""),
                )
                self.assertEqual(self.record()["phase"], asked_not_read(100))

                question = self.run_prompt(
                    cross_session("conversation-pause", QUESTION),
                    now=120,
                )
                self.assert_holds_only(question)
                self.assertEqual(self.record()["phase"], asked_read(100, 0))

                question_reply = self.run_stop(now=130)
                self.assertEqual(
                    (
                        question_reply.returncode,
                        question_reply.stdout,
                        question_reply.stderr,
                    ),
                    (0, "", ""),
                )
                self.assertEqual(self.record()["phase"], asked_read(100, 1))

                answer = self.parsed_reply(self.run_prompt(prompt, now=140))
                if prompt == "yes":
                    self.assertEqual(
                        answer["systemMessage"],
                        "Automatic updates are back on: status reports.",
                    )
                    self.assertFalse(
                        (self.pause_root / f"{SESSION}.json").exists()
                    )
                    self.assertTrue(
                        (instance / "state").read_text().startswith("ENABLED=1\n")
                    )
                else:
                    self.assertEqual(
                        answer["systemMessage"],
                        f"Automatic updates stay off. {ASK_AGAIN}",
                    )
                    self.assertEqual(self.record()["phase"], {"kind": "kept_off"})
                    self.assertTrue(
                        (instance / "state").read_text().startswith("ENABLED=0\n")
                    )

    def test_newer_reply_reserves_bare_answers_for_session_until_timeout(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        for prompt in ("yes", "no"):
            with self.subTest(prompt=prompt):
                self.set_enabled(instance, False, paused=True)
                _ = self.write_record(
                    asked_not_read(100),
                    instances=(instance.name,),
                )
                question = self.run_prompt(
                    cross_session("conversation-pause", QUESTION),
                    now=105,
                )
                self.assert_holds_only(question)
                for ended_at in (110, 120):
                    stopped = self.run_stop(now=ended_at)
                    self.assertEqual(
                        (stopped.returncode, stopped.stdout, stopped.stderr),
                        (0, "", ""),
                    )
                asked = asked_read(100, 2)
                self.assertEqual(self.record()["phase"], asked)

                typed = self.run_prompt(prompt, now=200)
                self.assert_holds_only(typed)
                self.assertEqual(self.record()["phase"], asked)
                self.assertEqual(
                    self.run_cli("status").stdout,
                    "paused: status reports (asked; a newer reply ended; "
                    + "bare yes/no belongs to the session)\n",
                )

                before_timeout = self.run_cli("tick", now=399)
                self.assertEqual(before_timeout.returncode, 0, before_timeout.stderr)
                self.assertEqual(self.record()["phase"], asked)
                self.assertTrue(
                    (instance / "state").read_text().startswith("ENABLED=0\n")
                )

                timed_out = self.run_cli("tick", now=400)
                self.assertEqual(timed_out.returncode, 0, timed_out.stderr)
                self.assertEqual(
                    self.record()["phase"],
                    {"kind": "returned", "returned_at": 400},
                )
                self.assertTrue(
                    (instance / "state").read_text().startswith("ENABLED=1\n")
                )

    def test_asked_records_without_reading_use_reply_count_or_default(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        legacy_records: tuple[tuple[dict[str, object], int], ...] = (
            ({"kind": "asked", "asked_at": 100}, 1),
            (
                {
                    "kind": "asked",
                    "asked_at": 100,
                    "replies_ended_since_question": 2,
                },
                2,
            ),
        )
        for phase, replies_ended in legacy_records:
            with self.subTest(replies_ended=replies_ended):
                path = self.write_record(phase, instances=(instance.name,))
                with patch.dict(os.environ, self.environment, clear=True):
                    record = conversation_pause.read_record(path)
                    self.assertEqual(
                        record.phase,
                        conversation_pause.Asked(
                            100,
                            conversation_pause.QuestionRead(replies_ended),
                        ),
                    )
                    conversation_pause.write_record(record)
                self.assertEqual(
                    self.record()["phase"],
                    asked_read(100, replies_ended),
                )

        path = self.write_record(
            {"kind": "asked", "asked_at": 100},
            instances=(instance.name,),
        )
        reply = self.parsed_reply(self.run_prompt("yes", now=200))
        self.assertEqual(
            reply["systemMessage"],
            "Automatic updates are back on: status reports.",
        )
        self.assertFalse(path.exists())
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))

    def test_session_answer_commands_apply_after_newer_reply(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        for prompt, action in (
            ("Please return the automatic updates", "resume"),
            ("Keep the automatic updates off", "keep"),
        ):
            with self.subTest(action=action):
                self.set_enabled(instance, False, paused=True)
                _ = self.write_record(
                    asked_read(100, 2),
                    instances=(instance.name,),
                )
                reply = self.parsed_reply(self.run_prompt(prompt, now=200))
                output = cast(dict[str, object], reply["hookSpecificOutput"])
                self.assertEqual(output["additionalContext"], OTHER_ANSWER_CONTEXT + "\n\n" + HOLDS_CONTEXT)

                command = self.run_cli(action, now=210)
                self.assertEqual(command.returncode, 0, command.stderr)
                if action == "resume":
                    self.assertEqual(
                        command.stdout,
                        "automatic updates on: status reports\n",
                    )
                    self.assertFalse(
                        (self.pause_root / f"{SESSION}.json").exists()
                    )
                    self.assertTrue(
                        (instance / "state").read_text().startswith("ENABLED=1\n")
                    )
                else:
                    self.assertEqual(command.stdout, "automatic updates stay off\n")
                    self.assertEqual(self.record()["phase"], {"kind": "kept_off"})
                    self.assertTrue(
                        (instance / "state").read_text().startswith("ENABLED=0\n")
                    )

    def test_asked_other_restarts_replying_and_a_peer_yes_changes_nothing(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        _ = self.write_record(asked_read(100, 1), instances=("unit-abc",))
        reply = self.parsed_reply(self.run_prompt("later", now=200))
        self.assertNotIn("systemMessage", reply)
        output = cast(dict[str, object], reply["hookSpecificOutput"])
        self.assertEqual(output["additionalContext"], OTHER_ANSWER_CONTEXT + "\n\n" + HOLDS_CONTEXT)
        self.assertEqual(self.record()["phase"], {"kind": "replying", "user_wrote_at": 200})
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

        # A peer is never the user: its "yes" neither answers the question nor restarts the wait.
        _ = self.write_record(asked_read(100, 1), instances=("unit-abc",))
        asked = self.record()["phase"]
        result = self.run_prompt(cross_session("natedev", "yes"), now=200)
        self.assert_holds_only(result)
        self.assertEqual(self.record()["phase"], asked)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_returned_yes_deletes_record_without_pausing_again(self) -> None:
        instance = self.create_instance("unit-abc")
        _ = self.write_record({"kind": "returned", "returned_at": NOW - 60})
        reply = self.parsed_reply(self.run_prompt("yes"))
        self.assertNotIn("systemMessage", reply)
        output = cast(dict[str, object], reply["hookSpecificOutput"])
        self.assertEqual(
            output["additionalContext"],
            "Automatic updates already returned on their own. Tell the user that in one line.\n\n" + HOLDS_CONTEXT,
        )
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertEqual(self.calls(self.notifier_log), [])

    def test_returned_no_pauses_again_and_keeps_updates_off(self) -> None:
        instance = self.create_instance("unit-abc")
        _ = self.write_record({"kind": "returned", "returned_at": NOW - 60})
        reply = self.parsed_reply(self.run_prompt("no"))
        self.assertEqual(reply, {
            "systemMessage": f"Automatic updates are off again: status reports. {ASK_AGAIN}",
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": NO_CONTEXT + "\n\n" + HOLDS_CONTEXT,
            },
        })
        self.assertEqual(self.record()["phase"], {"kind": "kept_off"})
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_returned_other_starts_a_new_pause(self) -> None:
        instance = self.create_instance("unit-abc")
        _ = self.write_record({"kind": "returned", "returned_at": 100})
        reply = self.parsed_reply(self.run_prompt("new topic", now=200))
        self.assertEqual(
            reply["systemMessage"],
            f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
        )
        self.assertEqual(
            self.record()["phase"],
            {"kind": "replying", "user_wrote_at": 200},
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_question_timeout_returns_updates_and_late_yes_removes_record(self) -> None:
        instance = self.create_instance(self.showrunner_timer("demo"), enabled=False, paused=True)
        unit_report = self.create_instance("unit-abc", enabled=False, paused=True)
        watcher = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            asked_read(100, 1),
            instances=(self.showrunner_timer("demo"), "unit-abc"),
        )
        tick = self.run_cli("tick", now=400)
        self.assertEqual(tick.returncode, 0, tick.stderr)
        self.assertEqual(
            self.record(),
            {
                "session_id": SESSION,
                "instances": [],
                "phase": {"kind": "returned", "returned_at": 400},
            },
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((unit_report / "state").read_text().startswith("ENABLED=1\n"))
        self.assertIn(["unpause", self.showrunner_timer("demo")], self.calls(self.notifier_log))
        self.assertIn(["unpause", "unit-abc"], self.calls(self.notifier_log))
        self.assertNotIn(["remove", "conversation-pause"], self.calls(self.notifier_log))
        self.assertTrue(watcher.exists())

        late = self.parsed_reply(self.run_prompt("yes", now=410))
        self.assertNotIn("systemMessage", late)
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue((unit_report / "state").read_text().startswith("ENABLED=1\n"))

    def test_timeout_restore_keeps_only_failed_items_for_retry(self) -> None:
        failed = self.create_instance("unit-alpha", enabled=False, paused=True)
        restored = self.create_instance("unit-beta", enabled=False, paused=True)
        watcher = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            asked_read(100, 1),
            instances=(failed.name, restored.name),
        )
        first = self.run_cli(
            "tick", now=400, extra_env={"FAIL_RESUME_FOR": failed.name}
        )
        self.assertEqual(first.returncode, 0)
        self.assertEqual(len(first.stderr.splitlines()), 1)
        self.assertIn(f"failed to resume: {failed.name}", first.stderr)
        self.assertEqual(self.record(), {
            "session_id": SESSION,
            "instances": [failed.name],
            "phase": asked_read(100, 1),
        })
        self.assertTrue((failed / "state").read_text().startswith("ENABLED=0\n"))
        self.assertTrue((restored / "state").read_text().startswith("ENABLED=1\n"))
        self.assertTrue(watcher.exists())

        second = self.run_cli("tick", now=401)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            self.record()["phase"], {"kind": "returned", "returned_at": 401}
        )
        calls = self.calls(self.notifier_log)
        self.assertEqual(calls.count(["unpause", failed.name]), 2)
        self.assertEqual(calls.count(["unpause", restored.name]), 1)

    def test_late_no_after_timeout_pauses_and_marks_kept_off(self) -> None:
        instance = self.create_instance("unit-abc")
        _ = self.write_record({"kind": "returned", "returned_at": 400})
        reply = self.parsed_reply(self.run_prompt("no", now=410))
        self.assertEqual(
            reply["systemMessage"],
            f"Automatic updates are off again: status reports. {ASK_AGAIN}",
        )
        self.assertEqual(self.record()["phase"], {"kind": "kept_off"})
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_kept_off_survives_tick_then_typed_message_starts_replying(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        watcher = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            {"kind": "kept_off"}, instances=("unit-abc",)
        )
        tick = self.run_cli("tick", now=100_000)
        self.assertEqual(tick.returncode, 0, tick.stderr)
        self.assertEqual(self.record()["phase"], {"kind": "kept_off"})
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))
        self.assertTrue(watcher.exists())

        prompt = self.run_prompt("another topic", now=100_001)
        self.assert_holds_only(prompt)
        self.assertEqual(
            self.record()["phase"],
            {"kind": "replying", "user_wrote_at": 100_001},
        )

    def test_kept_off_session_end_restores_items_and_removes_watcher(self) -> None:
        instance = self.create_instance(self.showrunner_timer("demo"), enabled=False, paused=True)
        watcher = self.create_instance("conversation-pause", run="tick")
        record_path = self.write_record(
            {"kind": "kept_off"},
            instances=(self.showrunner_timer("demo"),),
        )
        running = self.run_cli("tick", now=100)
        self.assertEqual(running.returncode, 0, running.stderr)
        self.assertTrue(record_path.exists())
        self.assertTrue(watcher.exists())

        gone = self.run_cli("tick", now=101, extra_env={"SESSION_RUNNING": "0"})
        self.assertEqual(gone.returncode, 0, gone.stderr)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse(record_path.exists())
        self.assertFalse(watcher.exists())

    def test_ended_session_restore_keeps_only_failed_items_for_retry(self) -> None:
        failed = self.create_instance("unit-alpha", enabled=False, paused=True)
        restored = self.create_instance("unit-beta", enabled=False, paused=True)
        watcher = self.create_instance("conversation-pause", run="tick")
        path = self.write_record(
            {"kind": "kept_off"},
            instances=(failed.name, restored.name),
        )
        first = self.run_cli(
            "tick",
            now=100,
            extra_env={"SESSION_RUNNING": "0", "FAIL_RESUME_FOR": failed.name},
        )
        self.assertEqual(first.returncode, 0)
        self.assertEqual(len(first.stderr.splitlines()), 1)
        self.assertIn(f"failed to resume: {failed.name}", first.stderr)
        self.assertEqual(self.record(), {
            "session_id": SESSION,
            "instances": [failed.name],
            "phase": {"kind": "kept_off"},
        })
        self.assertTrue(path.exists())
        self.assertTrue((restored / "state").read_text().startswith("ENABLED=1\n"))

        second = self.run_cli("tick", now=101, extra_env={"SESSION_RUNNING": "0"})
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertFalse(path.exists())
        self.assertFalse(watcher.exists())
        calls = self.calls(self.notifier_log)
        self.assertEqual(calls.count(["unpause", failed.name]), 2)
        self.assertEqual(calls.count(["unpause", restored.name]), 1)

    def test_missing_session_returns_updates_and_deletes_record(self) -> None:
        instance = self.create_instance(self.showrunner_timer("demo"), enabled=False, paused=True)
        _ = self.write_record(
            {"kind": "replying", "user_wrote_at": 10},
            instances=(self.showrunner_timer("demo"),),
        )
        result = self.run_cli(
            "tick", now=20, extra_env={"SESSION_RUNNING": "0"}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))

    def test_first_pause_creates_one_watcher_with_exact_arguments(self) -> None:
        _ = self.create_instance("unit-abc")
        first = self.run_prompt("hello")
        self.assertEqual(first.returncode, 0, first.stderr)
        command = (
            f"{self.root}/.claude/scripts/lib/py "
            f"{self.root}/.claude/scripts/hooks/conversation_pause.py tick"
        )
        self.assertIn(
            ["new", "conversation-pause", "--every", "1", "--run", command],
            self.calls(self.notifier_log),
        )
        second = self.run_prompt("again", now=NOW + 1)
        self.assertEqual(second.returncode, 0, second.stderr)
        watcher_creates = [
            call for call in self.calls(self.notifier_log)
            if call[:2] == ["new", "conversation-pause"]
        ]
        self.assertEqual(len(watcher_creates), 1)

    def test_tick_removes_watcher_when_no_record_exists(self) -> None:
        watcher = self.create_instance("conversation-pause", run="tick")
        result = self.run_cli("tick")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            ["remove", "conversation-pause"], self.calls(self.notifier_log)
        )
        self.assertFalse(watcher.exists())

    def test_returned_record_keeps_watcher_until_late_window_ends(self) -> None:
        watcher = self.create_instance("conversation-pause", run="tick")
        path = self.write_record({"kind": "returned", "returned_at": 100})
        result = self.run_cli("tick", now=399)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
        self.assertTrue(watcher.exists())
        self.assertNotIn(["remove", "conversation-pause"], self.calls(self.notifier_log))

        result = self.run_cli("tick", now=400)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(path.exists())
        self.assertFalse(watcher.exists())
        self.assertIn(["remove", "conversation-pause"], self.calls(self.notifier_log))

    def test_unknown_session_still_advances_timed_phases(self) -> None:
        failing = self.root / "sessions-fail.py"
        _ = failing.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(3)\n")
        failing.chmod(0o755)
        quiet_instance = self.create_instance(
            "unit-quiet", session_id="quiet-session", enabled=False, paused=True
        )
        asked_instance = self.create_instance(
            "unit-asked", session_id="asked-session", enabled=False, paused=True
        )
        kept_instance = self.create_instance(
            "unit-kept", session_id="kept-session", enabled=False, paused=True
        )
        watcher = self.create_instance("conversation-pause", run="tick")
        _ = self.write_record(
            {"kind": "quiet", "user_wrote_at": 10, "reply_ended_at": 100},
            instances=("unit-quiet",),
            session_id="quiet-session",
        )
        _ = self.write_record(
            asked_read(100, 1),
            instances=("unit-asked",),
            session_id="asked-session",
        )
        _ = self.write_record(
            {"kind": "kept_off"},
            instances=("unit-kept",),
            session_id="kept-session",
        )
        result = self.run_cli(
            "tick", now=1_000, extra_env={"CONVERSATION_PAUSE_SESSIONS": str(failing)}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.record("quiet-session")["phase"],
            {"kind": "question_pending", "due_at": 1_000},
        )
        self.assertEqual(
            self.record("asked-session")["phase"],
            {"kind": "returned", "returned_at": 1_000},
        )
        self.assertEqual(
            self.record("kept-session")["phase"], {"kind": "kept_off"}
        )
        self.assertTrue(
            (quiet_instance / "state").read_text().startswith("ENABLED=0\n")
        )
        self.assertTrue(
            (asked_instance / "state").read_text().startswith("ENABLED=1\n")
        )
        self.assertTrue(
            (kept_instance / "state").read_text().startswith("ENABLED=0\n")
        )
        self.assertEqual(self.calls(self.send_log), [])
        self.assertTrue(watcher.exists())

        result = self.run_cli(
            "tick", now=1_300, extra_env={"CONVERSATION_PAUSE_SESSIONS": str(failing)}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.record("quiet-session")["phase"],
            {"kind": "returned", "returned_at": 1_300},
        )
        self.assertTrue(
            (quiet_instance / "state").read_text().startswith("ENABLED=1\n")
        )
        self.assertEqual(
            self.record("kept-session")["phase"], {"kind": "kept_off"}
        )


    def test_unreadable_record_does_not_block_another_session(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        self.pause_root.mkdir(parents=True, exist_ok=True)
        _ = (self.pause_root / "a-broken.json").write_text("{not json")
        _ = self.write_record(
            asked_read(100, 1),
            instances=("unit-abc",),
        )
        result = self.run_cli("tick", now=400)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("conversation-pause: a-broken.json:", result.stderr)
        self.assertEqual(self.record()["phase"], {"kind": "returned", "returned_at": 400})
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))

    def test_yes_with_nothing_left_to_turn_on_reads_as_a_full_sentence(self) -> None:
        _ = self.write_record(
            asked_read(100, 1),
            instances=("unit-gone",), scheduled=False,
        )
        reply = self.parsed_reply(self.run_prompt("yes", now=200))
        self.assertEqual(reply["systemMessage"], "Automatic updates are back on.")
        output = cast(dict[str, object], reply["hookSpecificOutput"])
        self.assertIn(
            "They are back on. Confirm it in one line.", cast(str, output["additionalContext"])
        )
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_bare_yes_after_the_late_window_is_plain_typing(self) -> None:
        instance = self.create_instance("unit-abc")
        _ = self.write_record({"kind": "returned", "returned_at": 100})
        reply = self.parsed_reply(self.run_prompt("yes", now=400))
        self.assertEqual(
            reply["systemMessage"],
            f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
        )
        self.assertEqual(
            self.record()["phase"],
            {"kind": "replying", "user_wrote_at": 400},
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

    def test_status_after_an_automatic_return_reads_not_paused(self) -> None:
        _ = self.write_record({"kind": "returned", "returned_at": 100})
        result = self.run_cli("status")
        self.assertEqual((result.returncode, result.stdout), (0, "not paused (returned)\n"))

    def test_release_leaves_out_what_was_stopped_by_hand_since_the_pause(self) -> None:
        paused = self.create_instance("unit-abc", enabled=False, paused=True)
        stopped = self.create_instance(self.showrunner_timer("demo"), enabled=False)
        _ = self.write_record(
            {"kind": "replying", "user_wrote_at": 1},
            instances=(paused.name, stopped.name),
        )

        with patch.dict(os.environ, self.environment, clear=True):
            released = conversation_pause.release(SESSION)

        self.assertEqual(
            released,
            conversation_pause.PauseRecord(
                SESSION, (paused.name,), conversation_pause.Replying(1),
            ),
        )

    def test_a_record_written_while_footers_existed_still_loads(self) -> None:
        path = self.write_record({"kind": "kept_off"}, instances=("unit-abc",))
        fields = cast(dict[str, object], json.loads(path.read_text()))
        _ = path.write_text(json.dumps({**fields, "footers": ["demo"]}))
        self.assertEqual(conversation_pause.read_record(path), conversation_pause.PauseRecord(
            SESSION, ("unit-abc",), conversation_pause.KeptOff()))

    def test_release_returns_record_and_later_tick_resumes_nothing(self) -> None:
        instance = self.create_instance("unit-abc", enabled=False, paused=True)
        watcher = self.create_instance("conversation-pause", run="tick")
        path = self.write_record(
            {"kind": "kept_off"},
            instances=(instance.name,),
        )

        with patch.dict(os.environ, self.environment, clear=True):
            released = conversation_pause.release(SESSION)

        self.assertEqual(
            released,
            conversation_pause.PauseRecord(
                SESSION,
                (instance.name,),
                conversation_pause.KeptOff(),
            ),
        )
        self.assertFalse(path.exists())
        self.assertEqual(self.calls(self.notifier_log), [])

        result = self.run_cli("tick", now=NOW + 1)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))
        self.assertFalse(watcher.exists())
        self.assertNotIn(
            ["unpause", instance.name],
            self.calls(self.notifier_log),
        )

    def test_release_without_record_reports_absent(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            released = conversation_pause.release("never-paused")

        self.assertIs(released, conversation_pause.NoPauseRecord.ABSENT)

    def test_a_root_left_on_disk_does_not_stop_the_next_setup(self) -> None:
        # bugBV: a detached child wrote into the next test's root, so its removal failed and
        # every later setUp met that root. This root stays on disk while the next setUp runs.
        later = type(self)("test_release_is_not_a_command_line_verb")
        later.setUp()
        self.addCleanup(later.doCleanups)

        self.assertTrue(self.root.is_dir())
        self.assertNotEqual(later.root, self.root)
        self.assertTrue((later.root / "notifier.py").is_file())

    def test_release_is_not_a_command_line_verb(self) -> None:
        result = self.run_cli("release", SESSION)

        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, conversation_pause.USAGE + "\n")


if __name__ == "__main__":
    _ = unittest.main()
