"""Codex hooks give queued messages to the native session before they remove rows."""

from __future__ import annotations

import io
import json
import os
import runpy
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import cast, override
from unittest import main, mock

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message import review_hold, send
from scripts.production import fake_unit_host, staff
from scripts.production.staff_test_support import StaffTestCase
from scripts.herdr import pane_reader
from scripts.herdr.missing_binary import MISSING_HERDR_BIN


HOOK = Path(__file__).with_name("codex-queue-drain.py")
HOOK_MAIN = cast(Callable[[], int], runpy.run_path(str(HOOK))["main"])
THREAD = "00000000-0000-4000-8000-000000000011"
SENDER = "00000000-0000-4000-8000-000000000012"


class CodexQueueDrainTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **fake_unit_host.environment(self.root), "CODEX_HOME": str(self.root / ".codex"),
            "XDG_STATE_HOME": str(self.root / "state"), "CODEX_THREAD_ID": "inherited-thread",
            "CLAUDE_CODE_SESSION_ID": "", "HERDR_BIN": MISSING_HERDR_BIN,
            "CONF_DIR": str(HOOK.parents[2] / "config"),
        })))
        _ = self.enterContext(mock.patch.object(send, "STATE", self.root / "state/message"))
        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery"))
        member = staff.StaffRow(staff.StaffId(THREAD), "producer", "Agent", staff.StaffRoot(),
                               current_session=staff.StaffId(THREAD))
        _ = self.write_document({"schema": 2, "rows": [member.to_json()]})

    def test_hook_reads_current_thread_after_resume_or_exec(self) -> None:
        for arguments in (["codex", "resume", SENDER], ["codex", "exec"]):
            fake_unit_host.process(os.environ, 1234, 1, arguments, {"CODEX_HOME": os.environ["CODEX_HOME"]})
            for event in ("SessionStart", "PostToolUse"):
                with self.subTest(event=event, arguments=arguments), redirect_stderr(io.StringIO()) as warnings:
                    queue = self.keep(THREAD, "Current report.")
                    self.assertIn("Current report.", self.invoke(event))
                    self.assertEqual(warnings.getvalue(), "")
                    self.assertEqual(send.read_queue(queue), [])

    def test_complete_darwin_scan_reports_missing_command_timeout(self) -> None:
        def ps(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            if argv[-2:] == ["-p", "42"]:
                raise subprocess.TimeoutExpired(argv, 1)
            listing = f"42 1 {os.getuid()} codex\n" if "comm=" in argv[-1] else ""
            return subprocess.CompletedProcess(argv, 0, listing, "")

        with (mock.patch.dict(os.environ, {"HERDR_PLATFORM": "darwin"}),
              mock.patch.object(pane_reader, "run_program", side_effect=ps)):
            self.assertIn("timed out", " ".join(pane_reader.codex_process_scan().client_claims[1]))

    def test_darwin_shell_changes_do_not_block_absence(self) -> None:
        for command in ("/bin/sh -c true", "", "/Users/One User/bin/codex resume " + THREAD, "(codex)"):
            starts = bool(command)

            def ps(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                if argv[-2:] == ["-p", "42"]:
                    return subprocess.CompletedProcess(argv, 1, "", "")
                listing = ""
                if "comm=" in argv[-1]:
                    if not starts:
                        listing = f"42 1 {os.getuid()} /bin/sh\n"
                elif starts:
                    listing = f"42 {command}\n"
                return subprocess.CompletedProcess(argv, 0, listing, "")

            with (self.subTest(command=command), mock.patch.dict(os.environ, {"HERDR_PLATFORM": "darwin"}),
                  mock.patch.object(pane_reader, "run_program", side_effect=ps),
                  mock.patch.object(os, "kill", side_effect=ProcessLookupError)):
                if "codex" in command:
                    self.assertTrue(pane_reader.codex_process_scan().client_claims[1])
                else:
                    self.assertEqual(pane_reader.codex_process_scan().client_claims, ({}, []))

    def test_live_standalone_client_reads_its_messages(self) -> None:
        home = os.environ["CODEX_HOME"]
        arguments = ["codex", "--no-daemon", "resume", THREAD]
        for event in ("SessionStart", "PostToolUse"):
            for suffix in ("", "/", "/."):
                with self.subTest(event=event, suffix=suffix):
                    queue = self.keep(THREAD, "Standalone message.")
                    fake_unit_host.process(os.environ, 1234, 1, arguments, {"CODEX_HOME": home + suffix})
                    self.assertIn("Standalone message.", self.invoke(event))
                    self.assertEqual(send.read_queue(queue), [])
                    self.assertEqual(self.invoke(event), "")

    def test_unknown_client_keeps_hook_delivery(self) -> None:
        for arguments, failure in (
            (["codex"], ""),
            (["codex", "resume", "--last"], ""),
            (["codex"], "process_arguments"),
            (["codex"], "process_environment"),
            (["codex", "--no-daemon", "resume", THREAD], "process_environment"),
        ):
            fake_unit_host.process(os.environ, 1234, 1, arguments, {"CODEX_HOME": os.environ["CODEX_HOME"]})
            for event in ("SessionStart", "PostToolUse"):
                with self.subTest(event=event, arguments=arguments, failure=failure):
                    queue = self.keep(THREAD, "Read despite uncertainty.")
                    timeout = subprocess.TimeoutExpired("ps", 1)
                    with (mock.patch.object(pane_reader, failure, side_effect=timeout) if failure else nullcontext(),
                          redirect_stderr(io.StringIO()) as warnings):
                        self.assertIn("Read despite uncertainty.", self.invoke(event))
                    self.assertEqual(warnings.getvalue(), "")
                    self.assertEqual(send.read_queue(queue), [])
                    self.assertEqual(self.invoke(event), "")

    def keep(self, thread: str, text: str) -> Path:
        send.enqueue(send.Message(f"session:{thread}", "builder", "Review", text, text,
                                  "unit · builder", stamp=send.CodexSender(SENDER)),
                     "no live session", datetime(2026, 11, 7, tzinfo=timezone.utc),
                     recipient=send.StableRecipient(f"staff:{thread}"), order=send.QueueOrder(1))
        return send.queue_path(f"session-{thread}")

    def invoke(self, event: str) -> str:
        payload = {"hook_event_name": event, "session_id": THREAD}
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(HOOK_MAIN(), 0)
        return output.getvalue()

    def process_hook(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(HOOK)],
                              input=json.dumps({"hook_event_name": "PostToolUse", "session_id": THREAD}),
                              env=dict(os.environ), capture_output=True, text=True, check=False,
                              timeout=TEST_HANG_GUARD_SECS)

    def test_both_events_use_the_payload_identity_and_keep_the_sender_stamp(self) -> None:
        inherited = self.keep("inherited-thread", "Keep the parent's message.")
        before = inherited.read_bytes()
        for event in ("SessionStart", "PostToolUse"):
            with self.subTest(event=event):
                _ = self.keep(THREAD, "Read the review.")
                output = cast(dict[str, dict[str, str]], json.loads(self.invoke(event)))
                context = output["hookSpecificOutput"]
                self.assertEqual(context["hookEventName"], event)
                self.assertIn("Read the review.", context["additionalContext"])
                self.assertIn("Sender native id: codex:" + SENDER, context["additionalContext"])
                self.assertIn("Shown sender: unit · builder", context["additionalContext"])
                self.assertNotIn("Keep the parent's message.", context["additionalContext"])
                self.assertEqual(inherited.read_bytes(), before)
                self.assertEqual(self.invoke(event), "")

    def test_read_or_output_failure_keeps_every_message_for_a_retry(self) -> None:
        for operation in ("write", "flush", "read_text"):
            with self.subTest(operation=operation), mock.patch.object(staff, "authority_snapshot", staff.local_snapshot):
                director = staff.StaffId(THREAD)
                worker = staff.StaffId("worker-" + operation)
                body = "Detached run: " + operation
                send.queue_run_result(worker, operation, body)
                source = send.queue_path(send.staff_queue_key(worker))
                result, = send.read_queue(source)
                result["director_id"] = director
                with mock.patch.object(review_hold, "request_kept_delivery", side_effect=review_hold.mark_kept):
                    send.report_result_staff_error(result, staff.StaffUnreadable("offline"))
                send.save_result_attempt(result, due=True)
                transport = send.queue_path(send.staff_queue_key(director))
                queue = self.keep(THREAD, "First review.")
                _ = self.keep(THREAD, "Second review.")
                other = self.keep("inherited-thread", "Another review.")
                before = {path: path.read_bytes() for path in (queue, other)}
                payload = json.dumps({"hook_event_name": "PostToolUse", "session_id": THREAD})
                output = io.StringIO()
                with (mock.patch.object(sys, "stdin", io.StringIO(payload)), redirect_stdout(output),
                      mock.patch.object(Path if operation == "read_text" else output, operation,
                                        side_effect=PermissionError("read or output unavailable")),
                      self.assertRaises(OSError)):
                    _ = HOOK_MAIN()
                self.assertEqual({path: path.read_bytes() for path in before}, before)
                waiting, = send.read_queue(transport)
                self.assertIn(body, waiting["text"])
                pending, = send.read_queue(source)
                self.assertFalse(send.result_director_accepted(pending))
                self.assertIs(pending.get("duty_due"), True)
                retried = self.invoke("PostToolUse")
                self.assertEqual(retried.count(body), 1)
                with self.subTest(check="source"):
                    accepted, = send.read_queue(source)
                    self.assertTrue(send.result_director_accepted(accepted))
                    self.assertIs(accepted.get("duty_due"), False)
                self.assertEqual(retried.count("First review."), 1)
                self.assertEqual(retried.count("Second review."), 1)
                self.assertEqual(self.invoke("PostToolUse"), "")
                self.assertFalse(send.read_queue(transport))
                self.assertEqual(send.deliver_kept(director), 0)
                self.assertFalse(self.invoke("PostToolUse"))

    def test_concurrent_hook_processes_consume_the_queue_once(self) -> None:
        _ = self.keep(THREAD, "One review.")
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = (pool.submit(self.process_hook), pool.submit(self.process_hook))
            results = [future.result() for future in futures]
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        delivered = [result.stdout for result in results if result.stdout]
        self.assertEqual(len(delivered), 1)
        output = cast(dict[str, dict[str, str]], json.loads(delivered[0]))
        self.assertEqual(output["hookSpecificOutput"]["additionalContext"].count("One review."), 1)
        self.assertEqual(self.invoke("PostToolUse"), "")


if __name__ == "__main__":
    _ = main()
