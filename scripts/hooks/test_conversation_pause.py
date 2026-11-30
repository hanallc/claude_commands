"""Conversation pauses isolate reports until a quiet session chooses to return them."""

from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from typing import cast, override
from unittest.mock import Mock, patch


from scripts.production import session_pane
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id
from scripts.herdr import herdr
from scripts.message import review_hold, send
from scripts.message.relay_identity import relay_session_name
from scripts.production.unit_lookup import Place
from scripts.hooks import hook_dispatch, review_hold_delivery
from scripts.lib import script_prompts, test_hang_guard
from scripts.lib.script_envelope import script_prompt
from scripts.hooks.conversation_pause_test_support import (
    ASK_AGAIN, IDLE_NOTICE, NO_CONTEXT, NOW, OTHER_ANSWER_CONTEXT, PAUSE_CONTEXT,
    QUESTION, RETURN_SCHEDULE, SESSION, SETTINGS, ConversationPauseFixture,
    asked_not_read, asked_read, conversation_pause, cross_session, scheduled_wakeup,
)


class ConversationPauseRegistrationTests(unittest.TestCase):
    def test_pause_cases_keep_state_in_their_own_fixture_home(self) -> None:
        cases = (
            "test_second_pause_preserves_messages_from_an_unconfirmed_continuation",
            "test_second_pause_reuses_the_key_for_a_sealed_batch_with_a_lost_receipt",
            "test_manual_clear_preserves_the_continuation_for_held_messages",
            "test_review_release_reads_one_active_director_state",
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

    def test_review_release_reads_one_active_director_state(self) -> None:
        director = fixture_member("showrunner", name="director")
        pause = staff.Paused("2026-11-24T08:31:00-08:00", "operator", "review", keep_workers=True)
        _ = staff.set_hold(director.id, pause)
        row = staff.begin_resume(director.id, pause)
        assert isinstance(row.resume_pending, staff.ResumePending)
        session = str(director.current_session)
        key = row.resume_pending.key
        self.write_review_config("on")
        with patch.dict(os.environ, self.environment):
            send.record_once(key)
            review_hold.set_count(session, 2, 100, self.fail, record_keys=review_hold_delivery.record_keys)
            message = review_hold.ReviewMessage("shutdown", 101, "Continue where you stopped.",
                                                key=key, once_per_key=True)
            with review_hold.route(session, message, urgent=False, record_keys=review_hold_delivery.record_keys) as route:
                assert isinstance(route, review_hold.OpenReview)
                route.keep(message)
            reply = self.run_prompt("Continue review.", now=161, extra={"session_id": session})
            held_file = review_hold.held_file(session)
            contents = held_file.read_text()
        self.assertEqual(reply.returncode, 0, reply.stderr)
        self.assertNotIn("review hold:", reply.stderr)
        expected_header = contents.splitlines()[0]
        self.assertEqual(json.loads(reply.stdout), {"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": review_hold.held_notice(1, held_file, expected_header),
        }})
        self.assertEqual(contents.count("Continue where you stopped."), 1)
        self.assertEqual(staff.by_id(director.id), row)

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

    def test_other_sessions_and_prompts_record_no_activity(self) -> None:
        self.record_activity()
        plain = self.run_prompt("hello")
        self.assertEqual((plain.returncode, plain.stderr), (0, ""))
        _ = self.create_instance(self.showrunner_timer("demo"))
        for prompt in (cross_session("natedev", "continue"), "<task-notification>done</task-notification>",
                       "<system-reminder>hook output</system-reminder>"):
            self.assertEqual(self.run_prompt(prompt).returncode, 0)
        _ = self.create_instance("unit-scheduled", sender="unit-scheduled")
        self.assertEqual(self.run_prompt(cross_session("unit-scheduled", "update")).returncode, 0)
        # Record ignored sources without treating them as user activity.
        self.assertEqual(self.run_prompt("hello").returncode, 0)
        calls = self.activity_calls(5)
        self.assertCountEqual([call[2] for call in calls],
                              ["PeerPrompt", "HarnessNotice", "HarnessNotice", "ScriptPrompt", "UserTypedPrompt"])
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
                patch.object(herdr.Herdr, "panes", return_value=[{
                    "pane_id": pane, "workspace_id": "w1", "session_id": SESSION}]), \
                patch.object(herdr.Herdr, "result", return_value={"process_info": {
                    "shell_pid": 998041, "foreground_process_group_id": 998042,
                    "foreground_processes": [{"pid": 998042, "argv": ["claude"]}]}}), \
                patch.object(herdr, "native_process", return_value=herdr.NativeAgentProcess(herdr.EnvironmentThread(SESSION), "fixture-start", {})), \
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
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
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
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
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
        self.assertEqual((first.returncode, first.stdout, first.stderr), (0, "", ""))
        self.assertFalse((self.escalate_root / "typed").exists())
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

    def write_review_config(self, value: str) -> None:
        config = self.root / "review-config"
        config.mkdir(exist_ok=True)
        _ = (config / "send.conf").write_text(
            f"# one of: on, off\nreview_hold={value}\n"
            + "# range: 0.001..\nreview_hold_idle_minutes=1\n", encoding="utf-8")
        self.environment.update({"CONF_DIR": str(config), "USER_ZONE": "UTC"})

    def open_review(self, at: int = 100) -> None:
        self.write_review_config("on")
        with patch.dict(os.environ, self.environment):
            review_hold.set_count(SESSION, 2, at, self.fail,
                record_keys=review_hold_delivery.record_keys)

    def held_file(self) -> Path:
        return self.root / ".local/state/adhoc_review/.holds" / f"{SESSION}.held.md"

    def notice(self, count: int, header: str) -> str:
        return review_hold.held_notice(count, self.held_file(), header)

    def end_review(self, at: int) -> list[str]:
        held: list[str] = []
        with patch.dict(os.environ, self.environment):
            review_hold.set_count(SESSION, 0, at, held.append,
                record_keys=review_hold_delivery.record_keys)
        return held

    def test_native_peer_and_scheduled_prompts_are_saved_before_the_hook_blocks(self) -> None:
        self.open_review()
        for sender, body, at in (("Review peer", "The checks passed.\nURGENT: quoted text", 120),
                                 ("stall-watch", "Report the current status.", 121)):
            with self.subTest(sender=sender):
                reply = self.parsed_reply(self.run_prompt(cross_session(sender, body), now=at))
                self.assertEqual(reply, {
                    "decision": "block",
                    "reason": "Kept for the end of the review.",
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "suppressOriginalPrompt": True,
                    },
                })
        self.assertEqual(self.end_review(122), [
            f'2 held messages from the review in {self.held_file()}, under "Released at 00:02:02 UTC".'
            + " Read them at your own pace."])
        first_release = ("Released at 00:02:02 UTC\n\n"
                         + "1. Review peer\n   Sent: 00:02 UTC\n   Sender native id: uds:/tmp/source.sock\n"
                         + "   The checks passed.\n   URGENT: quoted text\n\n"
                         + "2. stall-watch\n   Sent: 00:02 UTC\n   Sender native id: uds:/tmp/source.sock\n"
                         + "   Report the current status.\n")
        self.assertEqual(self.held_file().read_text(encoding="utf-8"), first_release)
        self.assertEqual(stat.S_IMODE(self.held_file().stat().st_mode), 0o600)
        self.open_review(180)
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "A later report."), now=181))
        self.assertEqual(kept["decision"], "block")
        self.assertEqual(self.end_review(182), [
            f'1 held message from the review in {self.held_file()}, under "Released at 00:03:02 UTC".'
            + " Read it at your own pace."])
        self.assertEqual(self.held_file().read_text(encoding="utf-8"), first_release
                         + "\nReleased at 00:03:02 UTC\n\n"
                         + "1. Review peer\n   Sent: 00:03 UTC\n   Sender native id: uds:/tmp/source.sock\n"
                         + "   A later report.\n")

    def test_a_failed_append_keeps_the_messages_held(self) -> None:
        self.open_review()
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Held report."), now=101))
        self.assertEqual(kept["decision"], "block")
        self.held_file().mkdir()
        with self.assertRaises(IsADirectoryError):
            _ = self.end_review(102)
        self.held_file().rmdir()
        emitted: list[str] = []
        with patch.dict(os.environ, self.environment):
            review_hold.record_user_prompt(SESSION, 103, emitted.append, record_keys=review_hold_delivery.record_keys)
        self.assertEqual(emitted, [self.notice(1, "Released at 00:01:43 UTC")])
        self.assertEqual(self.held_file().read_text(encoding="utf-8").count("Held report."), 1)

    def release_one_report(self, text: str, at: int) -> str:
        """Hold one report, release it with a confirmed delivery and give the file text."""
        self.open_review(at)
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", text), now=at + 1))
        self.assertEqual(kept["decision"], "block")
        self.assertEqual(len(self.end_review(at + 2)), 1)
        return self.held_file().read_text(encoding="utf-8")

    def test_an_unconfirmed_release_after_a_confirmed_one_leaves_the_first_release(self) -> None:
        first_release = self.release_one_report("First report.", 100)
        self.open_review(110)
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Second report."), now=111))
        self.assertEqual(kept["decision"], "block")
        pending = review_hold.ReviewMessage("Later peer", 200, "Unsent report.", "session:later")
        with patch.dict(os.environ, self.environment), review_hold.route(
                SESSION, pending, urgent=False, record_keys=review_hold_delivery.record_keys) as release:
            assert isinstance(release, review_hold.ReleasedMessages)
            notice = review_hold.file_release(SESSION, release, 200, batch_only=False)
            self.assertEqual(notice, self.notice(1, "Released at 00:03:20 UTC"))
            self.assertIn("Second report.", self.held_file().read_text(encoding="utf-8"))
        self.assertEqual(self.held_file().read_text(encoding="utf-8"), first_release)
        self.assertEqual(len(self.end_review(201)), 1)
        self.assertIn("Second report.", self.held_file().read_text(encoding="utf-8"))

    def test_an_unconfirmed_release_keeps_the_file_when_it_changed_after_the_append(self) -> None:
        self.open_review()
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Held report."), now=101))
        self.assertEqual(kept["decision"], "block")
        pending = review_hold.ReviewMessage("Later peer", 200, "Unsent report.", "session:later")
        errors = io.StringIO()
        with patch.dict(os.environ, self.environment), redirect_stderr(errors), review_hold.route(
                SESSION, pending, urgent=False, record_keys=review_hold_delivery.record_keys) as release:
            assert isinstance(release, review_hold.ReleasedMessages)
            _ = review_hold.file_release(SESSION, release, 200, batch_only=False)
            with self.held_file().open("a", encoding="utf-8") as held:
                _ = held.write("Agent note.\n")
            changed = self.held_file().read_text(encoding="utf-8")
        self.assertEqual(self.held_file().read_text(encoding="utf-8"), changed)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("changed after the append", errors.getvalue())
        self.assertEqual(self.end_review(201), [self.notice(1, "Released at 00:03:21 UTC")])
        newest = self.held_file().read_text(encoding="utf-8").removeprefix(changed)
        self.assertTrue(newest.startswith("\nReleased at 00:03:21 UTC\n\n"), newest)
        self.assertIn("Held report.", newest)

    def test_a_partial_write_returns_the_file_to_its_size_before_the_append(self) -> None:
        first_release = self.release_one_report("First report.", 100)
        self.open_review(110)
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Partial report."), now=111))
        self.assertEqual(kept["decision"], "block")
        real_write = os.write
        writes: list[int] = []

        def partial_write(descriptor: int, data: bytes | memoryview) -> int:
            """Write part of the release, then fail on the next write to the same file."""
            if len(writes) == 1 and descriptor == writes[0]:
                writes.append(descriptor)
                raise OSError(28, "No space left on device")
            if not writes and b"Partial report." in bytes(data):
                writes.append(descriptor)
                return real_write(descriptor, bytes(data)[:20])
            return real_write(descriptor, data)

        with patch.object(os, "write", side_effect=partial_write), self.assertRaises(OSError):
            _ = self.end_review(112)
        self.assertEqual(len(writes), 2)
        self.assertEqual(self.held_file().read_text(encoding="utf-8"), first_release)
        self.assertEqual(len(self.end_review(113)), 1)
        self.assertEqual(self.held_file().read_text(encoding="utf-8").count("Partial report."), 1)

    def test_disabled_review_passes_native_prompts_with_an_open_count(self) -> None:
        self.open_review()
        for value in ("off", "invalid"):
            with self.subTest(value=value):
                self.write_review_config(value)
                reply = self.run_prompt(cross_session("Review peer", "The work is done."), now=101)
                self.assertEqual((reply.returncode, reply.stdout, reply.stderr), (0, "", ""))
        self.assertEqual(self.end_review(102), [])

    def test_disabled_review_allows_the_send_route_with_an_open_count(self) -> None:
        self.open_review()
        self.write_review_config("off")
        message = review_hold.ReviewMessage("Review peer", 101, "Send this update.")
        with patch.dict(os.environ, self.environment), review_hold.route(
            SESSION, message, urgent=False, record_keys=review_hold_delivery.record_keys,
        ) as delivery:
            assert isinstance(delivery, review_hold.ReleasedMessages)
            self.assertEqual(delivery.messages, ())

    def test_disabled_review_delivers_saved_messages_at_the_next_prompt(self) -> None:
        for prompt in (cross_session("Review peer", "New update."),
                       cross_session("stall-watch", "Report the current status."),
                       IDLE_NOTICE, "Continue the review."):
            with self.subTest(prompt=prompt):
                self.open_review()
                held = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Saved update."), now=101))
                self.assertEqual(held["decision"], "block")
                self.write_review_config("off")
                reply = self.parsed_reply(self.run_prompt(prompt, now=102))
                self.assertIn(self.notice(1, "Released at 00:01:42 UTC"), str(reply["hookSpecificOutput"]))
                self.assertIn("Saved update.", self.held_file().read_text(encoding="utf-8"))
                self.assertEqual(self.end_review(103), [])

    def test_count_set_while_disabled_preserves_items_without_opening_a_hold(self) -> None:
        self.write_review_config("off")
        with patch.dict(os.environ, self.environment):
            review_hold.set_count(SESSION, 2, 100, self.fail, record_keys=review_hold_delivery.record_keys)
            self.assertEqual(review_hold.item_count(SESSION), 2)
        self.write_review_config("on")
        reply = self.run_prompt(cross_session("Review peer", "The work is done."), now=101)
        self.assertEqual((reply.returncode, reply.stdout, reply.stderr), (0, "", ""))

    def test_native_urgent_prompt_passes_without_joining_the_hold(self) -> None:
        self.open_review()
        reply = self.run_prompt(cross_session("Review peer", "URGENT: Check the phase."), now=101)
        self.assertEqual((reply.returncode, reply.stdout, reply.stderr), (0, "", ""))
        self.assertEqual(self.end_review(102), [])

    def test_native_prompt_passes_after_review_end(self) -> None:
        self.open_review()
        self.assertEqual(self.end_review(101), [])
        reply = self.run_prompt(cross_session("Review peer", "The work is done."), now=102)
        self.assertEqual((reply.returncode, reply.stdout, reply.stderr), (0, "", ""))
        self.assertEqual(self.end_review(103), [])

    def test_idle_release_leaves_the_pause_reply_available_during_transport(self) -> None:
        _ = self.create_instance(self.showrunner_timer("demo"))
        self.open_review()
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Held update."), now=101))
        self.assertEqual(kept["decision"], "block")
        expired = self.run_prompt(cross_session("Review peer", "After the idle limit."), now=160)
        self.assertEqual((expired.returncode, expired.stdout, expired.stderr), (0, "", ""))
        message = review_hold.ReviewMessage("Later peer", 161, "New update.", "session:later")
        with patch.dict(os.environ, self.environment), review_hold.route(SESSION, message, urgent=False,
                                                           record_keys=review_hold_delivery.record_keys) as release:
            assert isinstance(release, review_hold.ReleasedMessages)
            self.assertEqual(release.new_message, message)
            entries = review_hold.numbered_entries(release.messages)
            self.assertIn("Held update.", entries)
            self.assertIn("New update.", entries)
            self.assertNotIn("After the idle limit.", entries)
            notice = review_hold.file_release(SESSION, release, 161, batch_only=False)
            batch = notice + "\n\n" + review_hold.numbered_entries((message,))
            typed = self.parsed_reply(self.run_prompt("Continue the review.", now=161))
            self.assertEqual(typed, {
                "systemMessage": f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": PAUSE_CONTEXT,
                },
            })
            reply = self.run_prompt(cross_session("Later peer", batch), now=161)
            self.assertEqual((reply.returncode, reply.stdout, reply.stderr), (0, "", ""))
            state = self.root / ".local/state/adhoc_review/.holds" / f"{SESSION}.json"
            self.assertIs(cast(dict[str, object], json.loads(state.read_text(encoding="utf-8")))["release_pending"], False)
            late = self.parsed_reply(self.run_prompt(cross_session("Review peer", "A late report."), now=161))
            self.assertEqual(late["decision"], "block")
            release.accepted_at = 161.0
        self.assertEqual(len(self.end_review(162)), 1)
        filed = self.held_file().read_text(encoding="utf-8")
        self.assertLess(filed.index("Held update."), filed.index("A late report."))
        self.assertNotIn("New update.", filed)

    def test_a_release_batch_passes_the_restarted_hold_and_a_late_message_waits(self) -> None:
        self.open_review()
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Held update."), now=101))
        self.assertEqual(kept["decision"], "block")
        emitted: list[str] = []
        with patch.dict(os.environ, self.environment):
            review_hold.record_user_prompt(SESSION, 170, emitted.append, record_keys=review_hold_delivery.record_keys)
        self.assertEqual(emitted, [self.notice(1, "Released at 00:02:50 UTC")])
        notice = self.notice(1, "Released at 00:02:51 UTC")
        entry = "1. Later peer\n   Sent: 00:02 UTC\n   Sender native id: session:later\n   New report."
        for path, body in (("relay", f"{notice}\nSender native id: session:later\n\n{entry}"),
                           ("postmaster", "Later peer: Messages from the review\nSender native id: session:later\n"
                                          + f"Tag: 0123abcd\n\n{notice}\n\n{entry}")):
            with self.subTest(path=path):
                reply = self.run_prompt(cross_session("Later peer", body), now=171)
                self.assertEqual((reply.returncode, reply.stdout, reply.stderr), (0, "", ""))
        late = self.parsed_reply(self.run_prompt(cross_session("Review peer", "A late report."), now=172))
        self.assertEqual(late["decision"], "block")
        self.assertEqual(len(self.end_review(173)), 1)
        filed = self.held_file().read_text(encoding="utf-8")
        self.assertEqual(filed.count("A late report."), 1)
        self.assertNotIn("New report.", filed)

    def test_failed_idle_release_restores_its_messages_before_newer_review_messages(self) -> None:
        self.open_review()
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Older report."), now=101))
        self.assertEqual(kept["decision"], "block")
        pending = review_hold.ReviewMessage("Later peer", 161, "Unsent report.", "session:later")
        with patch.dict(os.environ, self.environment), review_hold.route(SESSION, pending, urgent=False,
                                                           record_keys=review_hold_delivery.record_keys) as release:
            assert isinstance(release, review_hold.ReleasedMessages)
            notice = review_hold.file_release(SESSION, release, 161, batch_only=False)
            self.assertEqual(notice, self.notice(1, "Released at 00:02:41 UTC"))
            self.assertIn("Older report.", self.held_file().read_text(encoding="utf-8"))
            self.assertEqual(self.end_review(161), [])
            review_hold.set_count(SESSION, 2, 162, self.fail,
                record_keys=review_hold_delivery.record_keys)
            kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Newer report."), now=163))
            self.assertEqual(kept["decision"], "block")
        self.assertEqual(self.held_file().read_text(encoding="utf-8"), "")
        batches = self.end_review(164)
        self.assertEqual(len(batches), 1)
        filed = self.held_file().read_text(encoding="utf-8")
        self.assertEqual(filed.count("Released at"), 1)
        self.assertLess(filed.index("Older report."), filed.index("Newer report."))
        self.assertNotIn("Unsent report.", filed)

    def test_session_start_keeps_messages_until_the_hold_expires(self) -> None:
        self.open_review()
        kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Held update."), now=101))
        self.assertEqual(kept["decision"], "block")
        count = self.root / ".local/state/adhoc_review" / SESSION
        state = count.parent / ".holds" / f"{SESSION}.json"
        saved = state.read_bytes()
        batches: list[str] = []

        def receive(batch: str) -> None:
            batches.append(batch)
            reply = self.run_prompt(cross_session("Review peer", batch), now=160)
            self.assertEqual((reply.returncode, reply.stdout, reply.stderr), (0, "", ""))

        start_times = [datetime.fromtimestamp(at, timezone.utc) for at in (159, 160)]
        clock = Mock(wraps=datetime, now=Mock(side_effect=start_times))
        with patch.dict(os.environ, self.environment), patch.object(review_hold, "datetime", clock):
            review_hold.deliver_at_session_start(SESSION, batches.append,
                record_keys=review_hold_delivery.record_keys)
            self.assertEqual(batches, [])
            self.assertEqual(state.read_bytes(), saved)
            self.assertEqual(review_hold.item_count(SESSION), 2)
            kept = self.parsed_reply(self.run_prompt(cross_session("Review peer", "Second update."), now=159))
            self.assertEqual(kept["decision"], "block")
            review_hold.deliver_at_session_start(SESSION, receive,
                record_keys=review_hold_delivery.record_keys)
        self.assertEqual(len(batches), 1)
        self.assertIn("Held update.", self.held_file().read_text(encoding="utf-8"))
        self.assertIn("Second update.", self.held_file().read_text(encoding="utf-8"))
        self.assertEqual(self.end_review(161), [])

    def test_native_review_prompt_fails_open_when_the_hold_is_unreadable(self) -> None:
        self.open_review()
        state = self.root / ".local/state/adhoc_review/.holds" / f"{SESSION}.json"
        _ = state.write_text("{invalid JSON", encoding="utf-8")
        reply = self.run_prompt(cross_session("Review peer", "The work is done."), now=101)
        self.assertEqual((reply.returncode, reply.stdout), (0, ""))
        self.assertIn("review hold: Expecting property name", reply.stderr)
        self.assertEqual(state.read_text(encoding="utf-8"), "{invalid JSON")

    def test_native_review_prompt_fails_open_when_the_hold_write_fails(self) -> None:
        self.open_review()
        with patch.object(review_hold, "write_text_atomic", side_effect=PermissionError("fixture write refused")):
            reply = self.run_prompt(cross_session("Review peer", "The work is done."), now=101)
        self.assertEqual((reply.returncode, reply.stdout), (0, ""))
        self.assertIn("review hold: fixture write refused", reply.stderr)
        self.assertEqual(self.end_review(102), [])

    def test_idle_review_messages_use_the_same_hook_reply_as_the_pause(self) -> None:
        _ = self.create_instance(self.showrunner_timer("demo"))
        self.open_review()
        with patch.dict(os.environ, self.environment):
            message = review_hold.ReviewMessage("Review peer", 101, "The checks passed.", "session:peer")
            with review_hold.route(SESSION, message, urgent=False,
                     record_keys=review_hold_delivery.record_keys) as result:
                assert isinstance(result, review_hold.OpenReview)
                result.keep(message)
            reply = self.parsed_reply(self.run_prompt("Continue review.", now=161))
            self.assertEqual(reply, {
                "systemMessage": f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}",
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": PAUSE_CONTEXT + "\n\n" + self.notice(1, "Released at 00:02:41 UTC"),
                },
            })
            review_hold.set_count(SESSION, 1, 162, self.fail,
                record_keys=review_hold_delivery.record_keys)
            self.assertEqual(review_hold.item_count(SESSION), 1)
            follow_up = self.run_prompt("Next item.", now=162)
            self.assertEqual((follow_up.returncode, follow_up.stdout, follow_up.stderr), (0, "", ""))
            review_hold.set_count(SESSION, 0, 162, self.fail,
                record_keys=review_hold_delivery.record_keys)

    def test_typed_showrunner_prompt_pauses_reports_once(self) -> None:
        instance = self.create_instance(self.showrunner_timer("demo"))
        first = self.parsed_reply(self.run_prompt("hello", now=100))
        self.assertEqual(first, {
            "systemMessage": (
                f"Automatic updates paused while we talk: status reports. {RETURN_SCHEDULE}"
            ),
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": PAUSE_CONTEXT,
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
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout, "")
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
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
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
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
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
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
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
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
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
                self.assertEqual(
                    (result.returncode, result.stdout, result.stderr), (0, "", "")
                )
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
                self.assertEqual(
                    (result.returncode, result.stdout, result.stderr), (0, "", "")
                )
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
                self.assertEqual(
                    (scheduled.returncode, scheduled.stdout, scheduled.stderr), (0, "", "")
                )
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
                self.assertEqual(
                    (scheduled.returncode, scheduled.stdout, scheduled.stderr), (0, "", "")
                )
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
                        self.assertEqual(
                            (scheduled.returncode, scheduled.stdout, scheduled.stderr), (0, "", "")
                        )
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

        self.assertEqual(
            (scheduled.returncode, scheduled.stdout, scheduled.stderr), (0, "", "")
        )
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=1\n"))
        self.assertFalse((self.escalate_root / "typed").exists())
        self.assertFalse((self.pause_root / f"{SESSION}.json").exists())

    def test_scheduled_notice_agent_and_typed_slash_prompts(self) -> None:
        instance = self.create_instance(
            "unit-abc", sender="unit-abc"
        )
        scheduled = self.run_prompt(cross_session("unit-abc", "/unit:report"))
        self.assertEqual((scheduled.returncode, scheduled.stdout, scheduled.stderr), (0, "", ""))
        notice = self.run_prompt("<task-notification>done</task-notification>")
        self.assertEqual((notice.returncode, notice.stdout, notice.stderr), (0, "", ""))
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
        self.assertEqual((typed.returncode, typed.stdout, typed.stderr), (0, "", ""))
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
                self.assertEqual(
                    (question.returncode, question.stdout, question.stderr),
                    (0, "", ""),
                )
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
                            "They are back on: status reports. Confirm it in one line. "
                            "That yes answers only this question."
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
                "additionalContext": NO_CONTEXT,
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
                self.assertEqual(
                    (question.returncode, question.stdout, question.stderr),
                    (0, "", ""),
                )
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
                self.assertEqual(
                    (question.returncode, question.stdout, question.stderr),
                    (0, "", ""),
                )
                for ended_at in (110, 120):
                    stopped = self.run_stop(now=ended_at)
                    self.assertEqual(
                        (stopped.returncode, stopped.stdout, stopped.stderr),
                        (0, "", ""),
                    )
                asked = asked_read(100, 2)
                self.assertEqual(self.record()["phase"], asked)

                typed = self.run_prompt(prompt, now=200)
                self.assertEqual(
                    (typed.returncode, typed.stdout, typed.stderr),
                    (0, "", ""),
                )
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
                self.assertEqual(output["additionalContext"], OTHER_ANSWER_CONTEXT)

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
        self.assertEqual(output["additionalContext"], OTHER_ANSWER_CONTEXT)
        self.assertEqual(self.record()["phase"], {"kind": "replying", "user_wrote_at": 200})
        self.assertTrue((instance / "state").read_text().startswith("ENABLED=0\n"))

        # A peer is never the user: its "yes" neither answers the question nor restarts the wait.
        _ = self.write_record(asked_read(100, 1), instances=("unit-abc",))
        asked = self.record()["phase"]
        result = self.run_prompt(cross_session("natedev", "yes"), now=200)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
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
            "Automatic updates already returned on their own. Tell the user that in one line.",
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
                "additionalContext": NO_CONTEXT,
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
        self.assertEqual((prompt.returncode, prompt.stdout, prompt.stderr), (0, "", ""))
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

    def test_release_is_not_a_command_line_verb(self) -> None:
        result = self.run_cli("release", SESSION)

        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, conversation_pause.USAGE + "\n")


if __name__ == "__main__":
    _ = unittest.main()
