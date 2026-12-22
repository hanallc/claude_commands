"""Codex hooks give queued messages to the native session before they remove rows."""

from __future__ import annotations

import io
import json
import os
import runpy
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, nullcontext, redirect_stderr, redirect_stdout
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
        self.attach()
        member = staff.StaffRow(staff.StaffId(THREAD), "producer", "Agent", staff.StaffRoot(),
                               current_session=staff.StaffId(THREAD))
        _ = self.write_document({"schema": 2, "rows": [member.to_json()]})

    def attach(self) -> None:
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "resume", THREAD],
                               {"CODEX_HOME": os.environ["CODEX_HOME"]})

    def assert_hook_fallback(self, event: str, reason: str, *, before_read: Callable[[], None] = lambda: None) -> None:
        text = "Read despite an incomplete client scan."
        queue = self.keep(THREAD, text)
        payload = json.dumps({"hook_event_name": event, "session_id": THREAD})
        output = io.StringIO()
        at_flush: list[str] = []
        stream = io.StringIO(payload)

        def read_payload() -> str:
            before_read()
            return payload

        def check_queue() -> None:
            self.assertIn(text, queue.read_text())
            at_flush.append(output.getvalue())

        with (mock.patch.object(sys, "stdin", stream), mock.patch.object(stream, "read", side_effect=read_payload),
              redirect_stdout(output),
              mock.patch.object(output, "flush", side_effect=check_queue),
              redirect_stderr(io.StringIO()) as warnings):
            self.assertEqual(HOOK_MAIN(), 0)
        self.assertEqual(len(at_flush), 1)
        self.assertIn(text, at_flush[0])
        self.assertIn(reason, warnings.getvalue())
        self.assertEqual(send.read_queue(queue), [])
        self.assertEqual(self.invoke(event), "")

    def test_fresh_standalone_ancestor_timeout_warns_and_delivers(self) -> None:
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "--no-daemon"],
                               {"CODEX_HOME": os.environ["CODEX_HOME"]})
        for event in ("SessionStart", "PostToolUse"):
            for failure in ("timed out", "incomplete"):
                with (self.subTest(event=event, failure=failure),
                      mock.patch.object(os, "uname", return_value=os.uname_result(("Darwin", "", "", "", ""))),
                      mock.patch.object(subprocess, "check_output", return_value=
                                        f"{os.getpid()} 999 Tue Nov  3 23:00:00 2026 S\n",
                                        side_effect=subprocess.TimeoutExpired("ps", 1) if failure == "timed out" else None)):
                    self.assert_hook_fallback(event, failure)

    def test_hook_scan_budget_preserves_fallback_delivery(self) -> None:
        for event in ("SessionStart", "PostToolUse"):
            elapsed = 0.0
            probes: list[float] = []

            def read_delay() -> None:
                nonlocal elapsed
                elapsed += 0.25

            def probe(argv: list[str], *, timeout: float, **options: object) -> subprocess.CompletedProcess[str]:
                nonlocal elapsed
                probes.append(timeout)
                if len(probes) == 1:
                    elapsed += 0.5
                    return subprocess.CompletedProcess(argv, 0, "", "")
                elapsed += timeout
                raise subprocess.TimeoutExpired(argv, timeout)

            with (self.subTest(event=event), mock.patch.dict(os.environ, {"HERDR_PLATFORM": "darwin"}),
                  mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
                  mock.patch.object(subprocess, "run", side_effect=probe)):
                self.assert_hook_fallback(event, "timed out", before_read=read_delay)
                self.assertEqual(len(probes), 2)
                self.assertLessEqual(probes[0], 1.75)
                self.assertLessEqual(elapsed, 2.0)
                probes.clear()
                elapsed = 0.0

                def slow_read() -> None:
                    nonlocal elapsed
                    elapsed += 2.5

                self.assert_hook_fallback(event, "deadline", before_read=slow_read)
                self.assertEqual(probes, [])

    def test_hook_client_warning(self) -> None:
        _ = self.write_document({"schema": 2, "rows": [
            staff.StaffRow(staff.StaffId(identity), "producer", name, staff.StaffRoot(),
                           current_session=staff.StaffId(identity)).to_json()
            for identity, name in ((THREAD, "Agent"), (SENDER, "builder"))]})
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "resume", THREAD], {})
        self.assert_hook_fallback("SessionStart", "unknown Codex account")
        rows = send.read_queue(send.queue_path("staff:" + SENDER))
        self.assertEqual(len(rows), 1)
        self.assertIn(THREAD, rows[0]["text"])
        self.assertIn("Arrival is not sure", rows[0]["text"])
        self.assertIn("unknown Codex account", rows[0]["text"])

    def test_missing_client_account_warns_and_delivers(self) -> None:
        for arguments in (["codex", "resume", THREAD], ["codex", "--no-daemon", "resume", THREAD]):
            fake_unit_host.process(os.environ, 1234, 1, arguments, {})
            for event in ("SessionStart", "PostToolUse"):
                with self.subTest(event=event, arguments=arguments):
                    self.assert_hook_fallback(event, "account")

    def test_complete_darwin_scan_reports_missing_command_timeout(self) -> None:
        def ps(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if argv[-2:] == ["-p", "42"]:
                raise subprocess.TimeoutExpired(argv, 1)
            listing = f"42 1 {os.getuid()} codex\n" if "comm=" in argv[-1] else ""
            return subprocess.CompletedProcess(argv, 0, listing, "")

        with (mock.patch.dict(os.environ, {"HERDR_PLATFORM": "darwin"}),
              mock.patch.object(pane_reader, "run_program", side_effect=ps)):
            for event in ("SessionStart", "PostToolUse"):
                with self.subTest(event=event):
                    self.assert_hook_fallback(event, "timed out")

    def test_darwin_shell_changes_do_not_block_absence(self) -> None:
        for command in ("/bin/sh -c true", "", "/Users/One User/bin/codex resume " + THREAD, "(codex)"):
            starts = bool(command)

            def ps(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                if argv[-2:] == ["-p", "42"]:
                    return subprocess.CompletedProcess(argv, 1, "", "")
                listing = ""
                if "comm=" in argv[-1]:
                    if not starts:
                        listing = f"42 1 {os.getuid()} /bin/sh\n"
                elif starts:
                    listing = f"42 1 Mon Dec 21 12:00:00 2026 {command}\n"
                return subprocess.CompletedProcess(argv, 0, listing, "")

            with (self.subTest(command=command), mock.patch.dict(os.environ, {"HERDR_PLATFORM": "darwin"}),
                  mock.patch.object(pane_reader, "run_program", side_effect=ps),
                  mock.patch.object(os, "kill", side_effect=ProcessLookupError)):
                if "codex" in command:
                    self.assertTrue(pane_reader.codex_process_scan().client_claims[1])
                else:
                    self.assertEqual(pane_reader.codex_process_scan().client_claims, ({}, []))

    def test_standalone_match_precedes_an_unclaimed_client(self) -> None:
        home = {"CODEX_HOME": os.environ["CODEX_HOME"]}
        for first in (True, False):
            for pid, matches in ((1234, first), (1235, not first)):
                args = ["codex", "--no-daemon"] + (["resume", THREAD] if matches else [])
                fake_unit_host.process(os.environ, pid, 1, args, home)
            scan = pane_reader.codex_process_scan()
            scan.candidates.sort()
            with (self.subTest(first=first), mock.patch.object(pane_reader.process_start, "running_ancestor_starts",
                                                               return_value={})):
                self.assertTrue(pane_reader.standalone_hook_client(scan, Path(home["CODEX_HOME"]), THREAD))

    def test_hook_saves_notices_together_or_reports_each_sender(self) -> None:
        fake_unit_host.process(os.environ, 1234, 1, ["codex", "resume", THREAD], {})
        for fault in ("none", "expired", "busy", "late", "SessionStart", "PostToolUse"):
            hook_event = fault in ("SessionStart", "PostToolUse")
            _ = self.keep(THREAD, "First report")
            _ = self.keep(THREAD, "Second report")
            elapsed = 0.0
            writes: list[Path] = []
            save = send._write_queue

            def write(path: Path, rows: list[send.QueueRow]) -> None:
                nonlocal elapsed
                if rows:
                    writes.append(path)
                elif fault in ("expired", "late"):
                    elapsed = 10.0 if fault == "expired" else 9.99
                save(path, rows)

            lock = review_hold.lock_message_state

            def acquire(directory: Path, *, timeout: float | None = None) -> AbstractContextManager[None]:
                if hook_event and timeout is None and sys.stdout.tell():
                    self.assertEqual(log.getvalue().count("builder"), 2)
                    self.assertIn("Arrival is not sure", log.getvalue())
                if fault == "busy" and timeout == 0:
                    raise review_hold.MessageStateBusy("busy")
                return lock(directory, timeout=timeout)

            with (self.subTest(fault=fault), mock.patch.object(send, "_write_queue", side_effect=write),
                  mock.patch.object(review_hold, "lock_message_state", side_effect=acquire),
                  mock.patch.object(time, "monotonic", side_effect=lambda: elapsed),
                  redirect_stderr(io.StringIO()) as log):
                text = self.invoke(fault if hook_event else "PostToolUse")
                self.assertIn("First report", text)
                self.assertIn("Second report", text)
                self.assertEqual(len(writes), 1 if fault in ("none", "SessionStart", "PostToolUse") else 0)
                if fault != "none":
                    self.assertEqual(log.getvalue().count("builder"), 2)
                    self.assertIn("Arrival is not sure", log.getvalue())

    def test_live_standalone_client_reads_its_messages(self) -> None:
        home = os.environ["CODEX_HOME"]
        arguments = ["codex", "--no-daemon", "resume", THREAD]
        for event in ("SessionStart", "PostToolUse"):
            for suffix in ("", "/", "/."):
                with self.subTest(event=event, suffix=suffix):
                    queue = self.keep(THREAD, "Standalone message.")
                    before = queue.read_bytes()
                    fake_unit_host.process(os.environ, 1234, 1, arguments, {"CODEX_HOME": home + "-other"})
                    self.assertEqual(self.invoke(event), "")
                    self.assertEqual(queue.read_bytes(), before)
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
                    self.assertIn("timed out" if failure else "no thread claim", warnings.getvalue())
                    self.assertEqual(send.read_queue(queue), [])
                    self.assertEqual(self.invoke(event), "")

    def test_disconnect_during_queue_read_preserves_the_message(self) -> None:
        queue = self.keep(THREAD, "Read on return.")
        before = queue.read_bytes()
        read = Path.read_text

        def disconnect(path: Path, encoding: str | None = None, errors: str | None = None,
                       newline: str | None = None) -> str:
            text = read(path, encoding=encoding, errors=errors, newline=newline)
            if path == queue:
                fake_unit_host.process(os.environ, 1234, 1, ["sh"], {})
            return text

        with mock.patch.object(Path, "read_text", disconnect):
            self.assertEqual(self.invoke("PostToolUse"), "")
        self.assertEqual(queue.read_bytes(), before)
        self.attach()
        self.assertIn("Read on return.", self.invoke("SessionStart"))

    def test_disconnect_leaves_the_message_for_the_next_client(self) -> None:
        queue = self.keep(THREAD, "Read after resume.")
        before = queue.read_bytes()
        fake_unit_host.process(os.environ, 1234, 1, ["sh"], {})
        with mock.patch.object(send, "log_kept_locked", wraps=send.log_kept_locked) as record:
            self.assertEqual(self.invoke("PostToolUse"), "")
            record.assert_not_called()
        self.assertEqual(queue.read_bytes(), before)
        self.attach()
        self.assertIn("Read after resume.", self.invoke("SessionStart"))
        self.assertEqual(self.invoke("PostToolUse"), "")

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
            with self.subTest(operation=operation):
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
                retried = self.invoke("PostToolUse")
                self.assertEqual(retried.count("First review."), 1)
                self.assertEqual(retried.count("Second review."), 1)
                self.assertEqual(self.invoke("PostToolUse"), "")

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
