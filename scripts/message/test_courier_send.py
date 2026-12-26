"""Test that send.py gives the mail of a transferred member to cargo-courier."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import sys
import time
from typing import NamedTuple, cast, override
from unittest import mock
from uuid import uuid4

from scripts.accounts import moves
from scripts.agents import stop_resume
from scripts.lib import process_start
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import courier_send, mailbox_guard, review_hold, send, send_result
from scripts.message.courier_result_test_support import (
    CONFIRMED, FAILED, HELD, ID, RESULT_TABLE, SAVED, SUBMITTED, UNCERTAIN, CourierResult,
)
from scripts.message.send_test_support import local_options, setUpModule as setUpModule
from scripts.message.test_courier_guard import BODY, MEMBER, OWNER_KEY, UNKNOWN, CourierGuardFixture
from scripts.production import courier_index, staff
from scripts.production.staff_test_support import fixture_runtime_id, isolated_staff_file

KEY = "report"
ONCE = ("--key", KEY, "--once-per-key")
# The options of a review page for words of the user. The window has no practical end.
WORDS = ("--review-delivery", "--key", KEY, "--recipient-key", "recipient", "--repeat-minutes", "52560000", "--urgent")
REFUSED = CourierResult(2, f"REFUSED: a reason\n{ID}")
NO_RECORD = CourierResult(5, f"PENDING: no record of this message\n{ID}SEND_STATE: unknown\n")
SILENT = CourierResult(1, "")
NO_AGE = timedelta()
# The program saves its call, tests each lock of send.py, and prints the result that the test chose.
PROGRAM_TEXT = """#!{python} -IS
import fcntl, json, pathlib, sys
root = pathlib.Path({root!r})
status = root / "status-answer"
held = []
for path in root.rglob("*"):
    if path.is_file() and "lock" in path.name:
        with path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(str(path.relative_to(root)))
keys = root / "keys.json"
with (root / "calls").open("a") as calls:
    print(json.dumps([sys.argv[1:], sys.stdin.read(), held, keys.read_text() if keys.exists() else ""]), file=calls)
source = status if sys.argv[1] == "status" and status.exists() else root / "answer"
answer = json.loads(source.read_text())
sys.stdout.write(answer[1])
sys.exit(answer[0])
"""


class Call(NamedTuple):
    """One start of the test program."""

    arguments: list[str]
    body: str
    held_locks: list[str]
    keys: str

    def option(self, name: str) -> str:
        return self.arguments[self.arguments.index(name) + 1]


class CourierSendFixture(CourierGuardFixture):
    """A test program in place of cargo-courier."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.program: Path = Path()
        self.start: datetime = send.now()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.program = self.root / "cargo-courier"
        _ = self.program.write_text(PROGRAM_TEXT.format(python=sys.executable, root=str(self.root)))
        self.program.chmod(0o755)
        _ = self.enterContext(mock.patch.object(courier_index, "find_courier", return_value=str(self.program)))
        self.answer(SAVED)

    def answer(self, result: CourierResult, status: CourierResult | None = None) -> None:
        """Set the result of each call. `status` is a different result for the status command."""
        _ = (self.root / "answer").write_text(json.dumps([result.exit_code, result.text]))
        path = self.root / "status-answer"
        path.unlink(missing_ok=True)
        if status is not None:
            _ = path.write_text(json.dumps([status.exit_code, status.text]))

    def calls(self) -> list[Call]:
        """Return the calls since the last read."""
        path = self.root / "calls"
        if not path.exists():
            return []
        lines = path.read_text().splitlines()
        path.unlink()
        return [Call(*cast(tuple[list[str], str, list[str], str], json.loads(line))) for line in lines]

    def state(self, key: str = KEY) -> send.KeyState | None:
        return send.read_key_states().get(key)

    def claimed(self) -> bool:
        return isinstance(send._courier_attempt(KEY, (OWNER_KEY,)), send.CourierAttempt)  # pyright: ignore[reportPrivateUsage]

    def run_main(self, *flags: str) -> tuple[int, list[str]]:
        options = local_options(["--to", "session:recipient", "--from", "fixture", "--text", BODY, *flags])
        with (mock.patch.object(send, "parse", return_value=options), redirect_stdout(io.StringIO()) as out,
              redirect_stderr(io.StringIO())):
            code = send.main(["--to", "session:recipient"])
        return code, out.getvalue().splitlines()

    def assert_nothing_saved(self) -> None:
        """send.py keeps no copy, no group and no pause file."""
        own = {self.root / name for name in ("calls", "answer", "status-answer")}
        self.assertEqual({path for path in self.saved() if path not in own}, set())
        self.assertEqual((self.relayed, self.queued(MEMBER)), ([], []))


class CourierSendTests(CourierSendFixture):
    def test_each_address_gives_one_exact_command(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        body = f"First line.\n{BODY}"
        for target in ("Recipient", OWNER_KEY, "session:recipient", f"uds:{self.root / 'recipient.sock'}"):
            for flags, extra in (((), []), (("--urgent",), ["--urgent"])):
                with self.subTest(target=target, flags=flags):
                    result = self.send_report("--text", body, "--timeout", "7", *flags, to=target)
                    self.assertEqual(result.outcome, "kept", result.detail)
                    call, = self.calls()
                    self.assertEqual(call.arguments, ["send", "--to", OWNER_KEY, "--id", call.option("--id"), "--from",
                                                      "fixture", "--timeout", "7", *extra])
                    self.assertEqual((call.body, call.held_locks), (body, []))
                    self.assertRegex(call.option("--id"), "^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        self.assert_nothing_saved()

    def test_a_codex_address_gives_the_staff_id(self) -> None:
        self.set_mailbox()
        self.assertEqual(self.send_report(to="codex:recipient").outcome, "kept")
        call, = self.calls()
        self.assertEqual(call.option("--to"), OWNER_KEY)

    def test_the_holder_of_a_worker_gets_the_text_with_its_heading(self) -> None:
        worker = replace(self.staff_rows["id-1"], kind="worker", parent=staff.ReportsTo(MEMBER))
        self.staff_rows[worker.id] = worker
        self.set_mailbox()
        result = self.send_report(*ONCE, to=send.staff_queue_key(worker.id))
        self.assertEqual(result.outcome, "kept", result.detail)
        call, = self.calls()
        self.assertEqual(call.option("--to"), OWNER_KEY)
        self.assertRegex(call.body, rf"\AWorker {worker.name}: .+\n{BODY}\Z")
        self.assert_nothing_saved()

    def test_each_result_settles_the_key(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        reader = self.add_reader()
        results = (*RESULT_TABLE, SILENT, CourierResult(-9, ""), CourierResult(0, "no result line\n"))
        for index, expected in enumerate(results):
            key = f"key-{index}"
            with self.subTest(result=expected.text):
                self.answer(expected)
                code, lines = self.run_main("--key", key, "--once-per-key")
                call, = self.calls()
                self.assertIn(call.option("--id"), call.keys)
                parsed = send_result.send_outcome(expected.exit_code, expected.text)
                state = self.state(key)
                copies, waiting = self.take(reader), self.take(send.outbox_identity(MEMBER))
                not_delivered = expected.exit_code in (2, 3)
                # A sender can be a program that no person reads. Thus the reader gets each message without a result.
                self.assertEqual([copy["text"].endswith(BODY) for copy in copies], [True] if code == 5 else [])
                self.assertEqual([entry["text"] for entry in waiting], [BODY] if not_delivered else [])
                if isinstance(parsed, send_result.UnconfirmedSendOutcome):
                    self.assertEqual((code, lines[1:3]), (5, [f"SEND_ID: {call.option('--id')}", "SEND_STATE: unknown"]))
                elif not_delivered:
                    self.assertEqual((code, lines), (
                        0, [f"KEPT: durable acceptance. {parsed.header.detail}. Saved the message. send.py sends it again"]))
                else:
                    printed = expected.text.splitlines()
                    self.assertEqual((code, lines[1:]), (expected.exit_code, printed[1:]))
                    self.assertIn(parsed.header.detail, lines[0])
                if expected.accepted or not_delivered:
                    self.assertTrue(send.once_accepted(key))
                    self.assertEqual(self.run_main("--key", key, "--once-per-key"), (0, [f"SKIPPED: {send.ONCE_ACCEPTED}"]))
                    with redirect_stdout(io.StringIO()) as receipt:
                        self.assertEqual(send.main(["once-receipt", key]), 0)
                    self.assertTrue(receipt.getvalue().startswith("SKIPPED: "))
                elif code == 5:
                    self.assertIn(call.option("--id"), json.dumps(state))
                else:
                    self.assertEqual((code, send.once_accepted(key), "pending" in (state or {})), (4, False, False))
                self.assertEqual(self.calls(), [])
        self.assertEqual((self.relayed, self.queued(MEMBER)), ([], []))

    def test_an_absent_program_saves_the_message_and_gives_one_notice(self) -> None:
        self.session("recipient", "Recipient")
        reader = self.add_reader()
        self.set_mailbox()
        with mock.patch.object(courier_index, "find_courier", side_effect=courier_index.CourierAbsent("no program")):
            code, lines = self.run_main(*ONCE)
            self.assertEqual((code, len(lines)), (0, 1))
            self.assertIn("no program. Saved the message", lines[0])
            self.assertEqual(self.run_main(*ONCE), (0, [f"SKIPPED: {send.ONCE_ACCEPTED}"]))
            self.assertEqual(self.send_report().outcome, "kept")
        self.assertEqual([entry["text"] for entry in self.outbox()], [BODY] * 2)
        notice, = self.queued(reader)
        self.assertIn("Install cargo-courier", notice["text"])
        self.assertNotIn(BODY, notice["text"])
        self.assertIn("from send.py. REFUSED: ", notice["text"])

    def test_a_program_that_exceeds_its_time_stays_pending(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        _ = write_config_fixture(self.root / "config/send.conf", "courier.urgent.total_seconds=40\n")
        with mock.patch.object(send, "run", return_value=(None, "", "")) as run:
            short = self.send_report("--timeout", "7")
            self.assertEqual((short.outcome, run.call_args.args[2]), ("pending", 40 + courier_send.COURIER_EXIT_SECONDS))
            result = self.send_report(*ONCE, "--timeout", "50")
        self.assertEqual((result.outcome, run.call_args.args[2]), ("pending", 50 + courier_send.COURIER_EXIT_SECONDS))
        self.assertTrue(self.claimed())

    def test_a_routine_repeat_uses_the_saved_id(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()

        def stop_before_program() -> None:
            with (mock.patch.object(send, "run", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt)):
                _ = self.send_report("--key", KEY)

        def stop_after_program() -> None:
            self.answer(SAVED)
            with (mock.patch.object(send, "_settle_courier", side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                _ = self.send_report("--key", KEY)

        def no_result() -> None:
            self.answer(SILENT)
            self.assertEqual(self.send_report("--key", KEY).outcome, "pending")

        for stop in (stop_before_program, stop_after_program, no_result):
            for answer, status, outcome, claimed in (
                    (SAVED, None, "kept", False), (UNCERTAIN, None, "pending", True), (REFUSED, None, "pending", True),
                    (HELD, None, "held", False), (FAILED, FAILED, "kept", False), (FAILED, SAVED, "kept", False),
                    (FAILED, NO_RECORD, "pending", True), (FAILED, UNCERTAIN, "pending", True),
                    (FAILED, REFUSED, "pending", True), (FAILED, SILENT, "pending", True)):
                with self.subTest(stop=stop.__name__, answer=answer.text, status=status):
                    stop()
                    self.assertTrue(self.claimed())
                    found = send._courier_attempt(KEY, (OWNER_KEY,))  # pyright: ignore[reportPrivateUsage]
                    assert isinstance(found, send.CourierAttempt)
                    _ = self.calls()
                    self.answer(answer, status)
                    self.assertEqual(self.send_report("--key", KEY).outcome, outcome)
                    call, *questions = self.calls()
                    self.assertEqual((call.arguments[0], call.option("--id"), call.body), ("send", found.claim["id"], BODY))
                    self.assertEqual([(question.arguments, question.body) for question in questions],
                                     [] if status is None else [(["status", "--to", OWNER_KEY, "--id", found.claim["id"],
                                                                  "--from", "fixture"], "")])
                    self.assertEqual(self.claimed(), claimed)
                    self.assertEqual(len(self.take(send.outbox_identity(MEMBER))), int(status == FAILED))
                    _ = send.reopen(KEY)
        self.assertEqual((self.relayed, self.queued(MEMBER)), ([], []))

    def test_an_urgent_repeat_asks_for_the_status(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        for status, answer, outcome, claimed in (
                (SAVED, SILENT, "kept", False), (FAILED, SILENT, "kept", False), (NO_RECORD, SAVED, "kept", False),
                (REFUSED, SAVED, "kept", False), (NO_RECORD, NO_RECORD, "pending", True), (SILENT, REFUSED, "pending", True)):
            with self.subTest(status=status.text, answer=answer.text):
                self.answer(SILENT)
                self.assertEqual(self.send_report("--key", KEY, "--urgent").outcome, "pending")
                first, = self.calls()
                self.answer(answer, status)
                result = self.send_report("--key", KEY, "--urgent")
                self.assertEqual(result.outcome, outcome)
                call, *repeats = self.calls()
                self.assertEqual((call.arguments, call.body), (["status", "--to", OWNER_KEY, "--id", first.option("--id"),
                                                                "--from", "fixture"], ""))
                # Without a stored result, the first attempt can have stopped before its send.
                self.assertEqual([(repeat.arguments, repeat.body) for repeat in repeats],
                                 [] if answer is SILENT else [(first.arguments, BODY)])
                self.assertEqual(len(self.take(send.outbox_identity(MEMBER))), int(status is FAILED))
                self.assertEqual(self.claimed(), claimed)
                if answer is REFUSED:
                    self.assertIn("arrival of the earlier message is unknown. Ask the recipient", result.detail)
                _ = send.reopen(KEY)

    def test_another_text_with_an_open_claim_waits_in_the_outbox(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        self.answer(SILENT)
        self.assertEqual(self.send_report("--key", KEY).outcome, "pending")
        _ = self.calls()
        for text in ("Another report.", "Another report.", "A third report."):
            result = self.send_report("--key", KEY, "--text", text)
            self.assertEqual((result.outcome, self.calls(), self.claimed()), ("kept", [], True), result.detail)
            self.assertIn(f"send.py reopen {KEY}", result.detail)
        self.assertEqual([entry["text"] for entry in self.take(send.outbox_identity(MEMBER))], ["Another report.", "A third report."])
        _ = send.reopen(KEY)
        self.assertEqual(self.send_report(*ONCE).outcome, "pending")
        # A once key is accepted with the first text that send.py saves.
        outcomes = [self.send_report(*ONCE, "--text", text).outcome for text in ("Another report.", "A third report.")]
        self.assertEqual((outcomes, [entry["text"] for entry in self.outbox()]), (["kept", "skipped"], ["Another report."]))

    def test_a_claim_ends_at_its_limit(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        _ = write_config_fixture(self.root / "config/send.conf", "courier.receipt.keep_hours=36\n")
        start = send.now()
        for window, limit in ((("--repeat-minutes", "60"), timedelta(hours=1)), ((), timedelta(hours=36))):
            for urgent in ((), ("--urgent",)):
                for text in (BODY, "Another report."):
                    with self.subTest(window=window, urgent=urgent, text=text):
                        flags = ("--key", KEY, *window, *urgent)
                        self.answer(SILENT)
                        with mock.patch.object(send, "now", return_value=start):
                            self.assertEqual(self.send_report(*flags).outcome, "pending")
                        first, = self.calls()
                        with mock.patch.object(send, "now", return_value=start + limit - timedelta(seconds=1)):
                            inside = self.send_report(*flags, "--text", text)
                        self.assertEqual(inside.outcome, "pending" if text == BODY else "kept")
                        self.assertEqual([call.option("--id") for call in self.calls()],
                                         [first.option("--id")] * (1 + len(urgent)) if text == BODY else [])
                        self.answer(SAVED)
                        with mock.patch.object(send, "now", return_value=start + limit):
                            later = self.send_report(*flags, "--text", text)
                        self.assertEqual(later.outcome, "kept", later.detail)
                        call, = self.calls()
                        self.assertEqual((call.arguments[0], call.body), ("send", text))
                        self.assertNotEqual(call.option("--id"), first.option("--id"))
                        self.assertFalse(self.claimed())
                        _ = send.reopen(KEY)

    def test_a_short_window_does_not_end_a_claim_during_its_calls(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        flags = ("--key", KEY, "--repeat-minutes", "0.25", "--timeout", "50")
        start, run = send.now(), send.run
        longest = timedelta(seconds=2 * courier_send.time_limit(50))
        repeats: list[send.Result] = []

        def slow_run(command: list[str], text: str, timeout: float, env: dict[str, str] | None = None) -> tuple[int | None, str, str]:
            with (mock.patch.object(send, "run", run),
                  mock.patch.object(send, "now", return_value=start + longest - timedelta(seconds=1))):
                # The present --timeout does not change the limit of the earlier send.
                repeats.append(self.send_report(*flags[:-1], "1"))
            return run(command, text, timeout, env)

        self.answer(SILENT)
        with mock.patch.object(send, "run", slow_run), mock.patch.object(send, "now", return_value=start):
            first = self.send_report(*flags)
        self.assertEqual([result.outcome for result in (first, *repeats)], ["pending", "pending"])
        one, two = self.calls()
        self.assertEqual(one.option("--id"), two.option("--id"))
        with mock.patch.object(send, "now", return_value=start + longest):
            _ = self.send_report(*flags)
        later, = self.calls()
        self.assertNotEqual(later.option("--id"), one.option("--id"))

    def test_a_window_of_zero_separates_messages_by_their_text(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        _ = write_config_fixture(self.root / "config/send.conf", "courier.receipt.keep_hours=36\n")
        start = send.now()

        def deliver(text: str, age: timedelta) -> str:
            with mock.patch.object(send, "now", return_value=start + age):
                result = self.send_report("--key", KEY, "--repeat-minutes", "0", "--text", text)
            self.assertEqual(result.outcome, "pending", result.detail)
            call, = self.calls()
            self.assertEqual((call.arguments[0], call.body), ("send", text))
            return call.option("--id")

        self.answer(SILENT)
        limit = timedelta(hours=36)
        first, *repeats = [deliver(BODY, age) for age in (timedelta(), timedelta(hours=1), limit - timedelta(seconds=1))]
        self.assertEqual(repeats, [first, first])
        other = deliver("Another report.", limit - timedelta(seconds=1))
        self.assertNotEqual(other, first)
        self.assertEqual(deliver("Another report.", limit), other)
        self.assertNotIn(deliver("Another report.", 2 * limit), (first, other))

    def test_the_claim_of_a_once_key_ends_at_its_limit(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        _ = write_config_fixture(self.root / "config/send.conf", "courier.receipt.keep_hours=24\n")
        self.answer(SILENT)
        start = send.now()
        with mock.patch.object(send, "now", return_value=start):
            first = self.send_report("--key", "a key", "--once-per-key")
        with mock.patch.object(send, "now", return_value=start + timedelta(hours=24, seconds=-1)):
            later = self.send_report("--key", "a key", "--once-per-key")
            other = self.send_report("--key", "a key", "--once-per-key", "--text", "Another report.")
        self.assertEqual((first.outcome, later.outcome, other.outcome), ("pending", "pending", "kept"))
        one, two = self.calls()
        self.assertEqual(one.option("--id"), two.option("--id"))
        for result in (first, later, other):
            self.assertIn("run `send.py reopen 'a key'`", result.detail)
        for text in (BODY, "Another report."):
            with self.subTest(text=text):
                self.answer(SILENT)
                with mock.patch.object(send, "now", return_value=start):
                    _ = self.send_report(*ONCE)
                self.answer(SAVED)
                _ = self.calls()
                with mock.patch.object(send, "now", return_value=start + timedelta(hours=24)):
                    results = [self.send_report(*ONCE, "--text", text) for _ in range(2)]
                self.assertEqual(([result.outcome for result in results], [call.body for call in self.calls()]),
                                 (["kept", "skipped"], [text]), results)
                _ = send.reopen(KEY)

    def test_an_announcement_and_a_pause_notice_go_as_urgent_mail(self) -> None:
        reader = self.add_reader()
        _ = self.pause_recipient()
        self.set_mailbox()
        notice = ("--from", "shutdown", "--summary", "agents lifecycle", "--text", review_hold.PAUSE_NOTICE)
        # The rule stops a late notice from a stop of a member that works again.
        for flags, body, rule, saved in ((("--announcement",), BODY, "", [BODY]),
                                         (notice, review_hold.PAUSE_NOTICE, f" {send.LATE_PAUSE_RULE}", [])):
            for answer, outcome in ((CONFIRMED, "sent"), (SAVED, "kept"), (REFUSED, "kept"), (FAILED, "kept"), (UNCERTAIN, "pending")):
                with self.subTest(body=body, answer=answer.text):
                    self.answer(answer)
                    result = self.send_report(*flags)
                    self.assertEqual(result.outcome, outcome, result.detail)
                    call, = self.calls()
                    self.assertEqual((call.arguments[-2:], call.body), (["--urgent", "--human"], body + rule))
                    not_delivered = answer in (REFUSED, FAILED)
                    waiting, copies = self.take(send.outbox_identity(MEMBER)), self.take(reader)
                    self.assertEqual([entry["text"] for entry in waiting], saved if not_delivered else [])
                    # A pause notice that did not go out must not arrive after the pause.
                    self.assertEqual([copy["text"].endswith(body) for copy in copies],
                                     [True] if answer is UNCERTAIN or not_delivered and not saved else [])
        self.assertEqual((self.relayed, self.queued(MEMBER)), ([], []))

    def test_a_resume_message_with_a_key_is_refused(self) -> None:
        row = self.pause_recipient()
        self.set_mailbox()
        assert isinstance(row.paused, staff.Paused)
        key = row.paused.resume_key(row.id)
        result = self.send_report("--from", "shutdown", "--summary", "agents lifecycle", "--key", key, "--once-per-key",
                                  "--text", review_hold.PAUSE_CONTINUATION)
        self.assertEqual((result.outcome, self.calls()), ("refused", []), result.detail)
        self.assertIn("cannot keep the rules of a resume message with a key", result.detail)

    def test_a_passed_deadline_is_not_an_absent_program(self) -> None:
        self.session("recipient", "Recipient")
        reader = self.add_reader()
        self.set_mailbox()
        late = mock.patch.object(send, "run", side_effect=TimeoutError("deadline passed"))
        with late:
            result = self.send_report(*ONCE)
        self.assertEqual((result.outcome, len(self.outbox())), ("kept", 1))
        self.assertIn("deadline passed", result.detail)
        _ = send.reopen(KEY)
        self.answer(SILENT)
        self.assertEqual(self.send_report(*ONCE).outcome, "pending")
        with late:
            self.assertEqual(self.send_report(*ONCE).outcome, "pending")
        self.assertTrue(self.claimed())
        with mock.patch.object(send, "run", side_effect=((FAILED.exit_code, FAILED.text, ""),
                                                             TimeoutError("deadline passed"))):
            between = self.send_report(*ONCE)
        self.assertEqual((between.outcome, self.claimed()), ("pending", True))
        self.assertIn("the result of the earlier send is unknown: deadline passed", between.detail)
        self.assertNotIn("did not start", between.detail)
        copy, = self.take(reader)
        self.assertTrue(copy["text"].endswith(BODY), copy["text"])
        with mock.patch.object(courier_index, "find_courier", side_effect=courier_index.CourierAbsent("no program")):
            self.assertEqual(self.send_report().outcome, "kept")
        notice, = self.queued(reader)
        self.assertIn("Install cargo-courier", notice["text"])

    def test_a_refused_move_prompt_gives_the_reason_of_cargo_courier(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        for answer in (REFUSED, FAILED):
            with self.subTest(answer=answer.text), redirect_stderr(io.StringIO()) as errors:
                self.answer(answer)
                saved = stop_resume._deliver_move_prompt("recipient", BODY)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual((saved, len(self.calls())), (moves.MoveResumeMessage.UNCONFIRMED, 1))
                reason = answer.text.splitlines()[0].partition(": ")[2]
                self.assertIn(f"resume message not sent: {reason}", errors.getvalue())
                self.assertNotIn("transferred", errors.getvalue())
                self.assert_nothing_saved()

    def test_an_absent_program_keeps_the_claim_of_a_repeat(self) -> None:
        self.session("recipient", "Recipient")
        reader = self.add_reader()
        self.set_mailbox()
        self.answer(SILENT)
        self.assertEqual(self.send_report(*ONCE).outcome, "pending")
        self.assertEqual(len(self.take(reader)), 1)
        with mock.patch.object(courier_index, "find_courier", side_effect=courier_index.CourierAbsent("no program")):
            self.assertEqual(self.send_report(*ONCE).outcome, "pending")
        notice, = (notice for notice in self.queued(reader) if BODY not in notice["text"])
        self.assertTrue(self.claimed())
        self.assertIn("from send.py. PENDING: ", notice["text"])

    def test_a_late_field_hands_the_send_over(self) -> None:
        check = mailbox_guard.require_old_mailbox

        def transfer_after_check(*targets: staff.StaffRow | str) -> None:
            check(*targets)
            self.set_mailbox()

        cases: dict[str, Callable[[], object]] = {
            "direct": lambda: self.session("recipient", "Recipient"),
            "pause": self.pause_recipient,
            "group": self.producer_batch,
        }
        for name, prepare in cases.items():
            for flags in ((), ("--key", KEY, "--repeat-minutes", "60"), ("--key", "once", "--once-per-key")):
                with self.subTest(write=name, flags=flags):
                    _ = prepare()
                    self.write_record()
                    with mock.patch.object(mailbox_guard, "require_old_mailbox", side_effect=transfer_after_check):
                        result = self.send_report(*flags)
                    self.assertEqual(result.outcome, "kept", result.detail)
                    call, = self.calls()
                    self.assertEqual((call.option("--to"), call.body), (OWNER_KEY, BODY))
                    self.assert_nothing_saved()
                    self.clear_mailbox()
                    _ = send.reopen(KEY), send.reopen("once")

    def test_a_field_after_the_text_went_out_starts_no_program(self) -> None:
        self.session("recipient", "Recipient")
        with mock.patch.object(send, "relay", side_effect=self.transfer_after_relay):
            result = self.send_report()
        self.assertEqual(self.calls(), [])
        self.assertIsInstance(result, send.UncertainRelayDelivery)

    def test_a_field_during_a_failed_relay_hands_the_send_over(self) -> None:
        def transfer(*_arguments: object) -> send.Result:
            self.set_mailbox()
            return send.RelayTransportFailure("failed", "socket closed before write")

        self.session("recipient", "Recipient")
        for flags in ((), ("--key", KEY), ONCE, ("--key", KEY, "--repeat-minutes", "60"),
                      ("--key", KEY, "--recipient-key", OWNER_KEY), (*ONCE, "--recipient-key", "duty:reports")):
            with self.subTest(flags=flags), mock.patch.object(send, "relay", side_effect=transfer) as relay:
                result = self.send_report(*flags)
                relay.assert_called_once()
                self.assertEqual(result.outcome, "kept", result.detail)
                call, = self.calls()
                self.assertEqual((call.option("--to"), call.body), (OWNER_KEY, BODY))
                self.assertNotIn("pending", self.state() or {})
                self.assert_nothing_saved()
                self.clear_mailbox()
                _ = send.reopen(KEY)

    def test_an_old_marker_ends_at_the_limit(self) -> None:
        self.session("recipient", "Recipient")
        _ = write_config_fixture(self.root / "config/send.conf", "courier.receipt.keep_hours=36\n")
        start = send.now()
        text = ("--text", "Another report.")
        for flags, limit in ((("--key", KEY), 36), (("--key", KEY, "--repeat-minutes", "60"), 1),
                             (("--key", KEY, "--recipient-key", OWNER_KEY), 36),
                             (("--key", KEY, "--recipient-key", "duty:reports"), 36)):
            for sender in ("live", "gone"):
                with self.subTest(flags=flags, sender=sender):
                    self.clear_mailbox()
                    with (mock.patch.object(send, "relay", side_effect=self.transfer_after_relay),
                          mock.patch.object(send, "now", return_value=start)):
                        # The repeat guard holds a fourth copy of one text.
                        _ = self.send_report(*flags, "--text", f"Report {flags} {sender}")
                    with ExitStack() as patches:
                        if sender == "gone":
                            _ = patches.enter_context(mock.patch.object(process_start, "process_start",
                                                                        return_value=process_start.Gone()))
                        with mock.patch.object(send, "now", return_value=start + timedelta(hours=limit, seconds=-1)):
                            inside = self.send_report(*flags, *text)
                        self.assertEqual((inside.outcome, self.calls()), ("pending", []), inside.detail)
                        with mock.patch.object(send, "now", return_value=start + timedelta(hours=limit)):
                            later = self.send_report(*flags, *text)
                    self.assertEqual(later.outcome, "kept", later.detail)
                    call, = self.calls()
                    self.assertEqual((call.arguments[0], call.body), ("send", "Another report."))
                    self.assertNotIn("pending", self.state() or {})
                    _ = send.reopen(KEY)

    def test_the_old_marker_of_a_once_key_names_the_command(self) -> None:
        self.session("recipient", "Recipient")
        _ = write_config_fixture(self.root / "config/send.conf", "courier.receipt.keep_hours=36\n")
        start = send.now()
        with (mock.patch.object(send, "relay", side_effect=self.transfer_after_relay),
              mock.patch.object(send, "now", return_value=start)):
            _ = self.send_report(*ONCE)
        with mock.patch.object(send, "now", return_value=start + timedelta(hours=36, seconds=-1)):
            results = [self.send_report(*ONCE)]
            with mock.patch.object(process_start, "process_start", return_value=process_start.Gone()):
                results.append(self.send_report(*ONCE))
        for result in results:
            self.assertEqual(result.outcome, "pending", result.detail)
            self.assertIn(f"run `send.py reopen {KEY}`", result.detail)
        self.assertEqual(self.calls(), [])
        with mock.patch.object(send, "now", return_value=start + timedelta(hours=36)):
            self.assertEqual(self.send_report(*ONCE).outcome, "kept")
        self.assertEqual([call.body for call in self.calls()], [BODY])

    def test_a_hand_over_keeps_the_marker_of_a_group(self) -> None:
        self.session("recipient", "Recipient")
        with mock.patch.object(send, "relay", side_effect=self.transfer_after_relay):
            _ = self.send_report("--key", KEY)
        with send.key_states() as states:
            states[KEY]["batch_submission"] = send.PreparedBatchSubmission(stage="prepared")
        with mock.patch.object(send, "now", return_value=send.now() + timedelta(days=90)):
            result = self.send_report("--key", KEY)
        self.assertEqual((result.outcome, self.calls()), ("pending", []))
        self.assertIn("pending", self.state() or {})

    def test_the_old_marker_of_an_untransferred_member_stays(self) -> None:
        self.session("recipient", "Recipient")
        with mock.patch.object(send, "relay", side_effect=self.transfer_after_relay) as relay:
            _ = self.send_report("--key", KEY)
            self.clear_mailbox()
            with mock.patch.object(send, "now", return_value=send.now() + timedelta(days=90)):
                result = self.send_report("--key", KEY, "--text", "Another report.")
        relay.assert_called_once()
        self.assertEqual((result.outcome, self.calls()), ("pending", []), result.detail)
        message = send.Message("session:recipient", "fixture", "", "Another report.", KEY, sent_header="")
        claimed = send.claim(message, send.StableRecipient(message.to), None, send.now() + timedelta(days=90), delivery_limit=40)
        self.assertIsInstance(claimed, send.RepeatPending)
        self.assertNotIn("reopen", result.detail)

    def transfer_after_relay(self, *_arguments: object) -> send.Result:
        self.set_mailbox()
        return send.UncertainRelayDelivery("failed", "no receipt")

    def test_only_the_lock_of_the_key_is_held(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        self.assertEqual(self.send_report(*ONCE).outcome, "kept")
        call, = self.calls()
        self.assertTrue(all(path.startswith("delivery-locks/") for path in call.held_locks), call.held_locks)

    def test_a_failed_broadcast_saves_no_message_for_the_member(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        self.answer(FAILED)
        result = self.send_report("--broadcast-notice", "broadcast:fixture:notice")
        self.assertEqual((result.outcome, len(self.calls()), self.queued(MEMBER)), ("failed", 1, []))

    def test_a_delivery_id_follows_the_result(self) -> None:
        _ = write_config_fixture(self.root / "config/staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=15\n")
        path = self.root / "staff.json"
        name = f"i6211-{uuid4().hex[:8]}-1-producer"
        native = staff.native_id(fixture_runtime_id(name))
        identity = staff.StaffId(fixture_runtime_id(f"{name}-staff"))
        self.session(native, name)
        row = staff.StaffRow(identity, "test_producer", name, staff.StaffRoot(), current_session=native,
                             unknown_fields={"mailbox": "cargo-courier"})
        _ = path.write_text(json.dumps({"schema": 2, "rows": [row.to_json()]}))
        delivery_id = f"{name}-delivery"
        with (isolated_staff_file(path, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")}),
              mock.patch.object(staff, "snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "local_snapshot", staff.mirror_authority_snapshot),
              mock.patch.object(staff, "authority_snapshot", staff.mirror_authority_snapshot)):
            _ = staff.publish_owner(row, native, "claude", send.machine(), started_at=send.now())

            def deliver(result: CourierResult, status: CourierResult | None = None) -> tuple[send.Result, list[str]]:
                self.answer(result, status)
                sent = self.send_report("--delivery-id", delivery_id, to=f"staff:{identity}")
                return sent, [call.option("--id") for call in self.calls()]

            # No caller repeats a send that gets its delivery ID from --once-per-key, so the outbox keeps it.
            self.answer(REFUSED)
            saved = self.send_report("--key", "once", "--once-per-key", to=f"staff:{identity}")
            self.assertEqual((saved.outcome, len(self.calls())), ("kept", 1), saved.detail)
            refused, (rejected,) = deliver(REFUSED)
            self.assertEqual((refused.outcome, staff.delivery_recorded(identity, delivery_id)), ("refused", False))
            pending, (first,) = deliver(SILENT)
            self.assertNotEqual(first, rejected)
            self.assertEqual(pending.outcome, "pending")
            self.assertIn(f"delivery {delivery_id!r} is uncertain", pending.detail)
            self.assertIsInstance(pending.courier, courier_send.CourierReport)
            for status in (NO_RECORD, REFUSED, SILENT):
                failed, (again, question) = deliver(FAILED, status)
                self.assertEqual((failed.outcome, again, question), ("pending", first, first), failed.detail)
                self.assertFalse(staff.delivery_recorded(identity, delivery_id))
            accepted, (repeat,) = deliver(SAVED)
            self.assertEqual((accepted.outcome, repeat), ("kept", first), accepted.detail)
            self.assertTrue(staff.delivery_recorded(identity, delivery_id))
            skipped, calls = deliver(SAVED)
            self.assertEqual((skipped.outcome, calls), ("skipped", []))
            self.answer(SILENT)
            for age, not_arrived in ((0, ""), (15, "No proof of arrival after 15 minutes.")):
                with mock.patch.object(send, "now", return_value=self.start + timedelta(minutes=age)):
                    words = self.send_report("--review-delivery", "--key", "words", "--delivery-id", f"{name}-words",
                                             to=f"staff:{identity}")
                self.assertEqual((words.outcome, words.not_arrived), ("pending", not_arrived), words.detail)

    def test_a_send_that_loses_a_rule_is_refused(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox(UNKNOWN)
        result = self.send_report()
        self.assertEqual((result.outcome, self.calls()), ("refused", []))
        self.assertIn("unknown mailbox owner", result.detail)
        self.assert_nothing_saved()

    def words_of_the_user(self, age: timedelta = NO_AGE, text: str = BODY) -> send_result.OutcomeHeader:
        """Send as a review page does, and read the result as the page does."""
        with mock.patch.object(send, "now", return_value=self.start + age):
            _, lines = self.run_main(*WORDS, "--text", text)
        header = send_result.parse_outcome("\n".join(lines))
        assert isinstance(header, send_result.OutcomeHeader), lines
        return header

    def test_words_of_the_user_stay_open_until_a_proof(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        for first, outcome in ((SAVED, "kept"), (SUBMITTED, "sent"), (UNCERTAIN, "pending")):
            for later in (SAVED, SUBMITTED, UNCERTAIN, NO_RECORD, SILENT, REFUSED):
                with self.subTest(first=first.text, later=later.text):
                    self.answer(first)
                    opened = self.words_of_the_user()
                    call, = self.calls()
                    self.assertEqual((opened.outcome, opened.not_arrived, call.arguments[0], call.body),
                                     (outcome, "", "send", BODY))
                    self.answer(REFUSED, later)
                    # The text of an accepted message can change on the page. The first text can have arrived.
                    for text in (BODY, "Another report."):
                        header = self.words_of_the_user(text=text)
                        self.assertIn(header.outcome, ("sent", "kept", "pending"))
                        self.assertIsNot(header.state, send_result.SendState.CONFIRMED)
                    self.answer(REFUSED, CONFIRMED)
                    proved = self.words_of_the_user()
                    self.assertEqual((proved.outcome, proved.state), ("sent", send_result.SendState.CONFIRMED))
                    self.assertEqual([(question.arguments[0], question.option("--id")) for question in self.calls()],
                                     [("status", call.option("--id"))] * 3)
                    self.assertEqual((self.words_of_the_user().outcome, self.calls()), ("skipped", []))
                    _ = send.reopen(KEY)
        self.assert_nothing_saved()

    def test_a_proof_at_the_first_send_closes_the_words(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        self.answer(CONFIRMED)
        self.assertEqual([self.words_of_the_user().outcome for _ in range(2)], ["sent", "skipped"])
        self.assertEqual([call.arguments[0] for call in self.calls()], ["send"])

    def test_a_failure_of_the_words_reaches_the_page(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        for first, status in ((SAVED, FAILED), (FAILED, None), (REFUSED, None)):
            with self.subTest(first=first.text):
                self.answer(first, status)
                header = self.words_of_the_user()
                if status is not None:
                    header = self.words_of_the_user()
                self.assertIn(header.outcome, ("failed", "refused"))
                self.assertFalse(self.claimed())
                # The page starts its own alert, and a new press of the button is a new send.
                _ = self.calls()
                self.answer(SAVED)
                self.assertEqual(self.words_of_the_user().outcome, "kept")
                self.assertEqual([call.arguments[0] for call in self.calls()], ["send"])
                _ = send.reopen(KEY)
        self.assertEqual(self.queued(MEMBER), [])

    def test_words_without_a_proof_give_one_copy_to_the_reader(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        reader = self.add_reader()
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=15\n")
        limit = timedelta(minutes=15)
        for first, status in ((SAVED, SAVED), (SAVED, NO_RECORD), (UNCERTAIN, UNCERTAIN), (SILENT, None)):
            with self.subTest(first=first.text, status=status):
                self.answer(first, status)
                for age in (timedelta(), limit - timedelta(seconds=1)):
                    self.assertEqual(self.words_of_the_user(age).not_arrived, "")
                self.assertEqual(self.take(reader), [])
                for age in (limit, limit * 2):
                    header = self.words_of_the_user(age)
                    self.assertEqual(header.not_arrived, "No proof of arrival after 15 minutes.")
                    self.assertTrue(header.send_id)
                copy, = self.take(reader)
                self.assertTrue(copy["text"].endswith(BODY), copy["text"])
                self.assertIn("No proof of arrival after 15 minutes. Ask the recipient.", copy["text"])
                self.answer(CONFIRMED)
                self.assertEqual(self.words_of_the_user(limit * 3).not_arrived, "")
                _ = send.reopen(KEY)
        self.answer(SAVED)
        _ = self.words_of_the_user()
        _ = self.words_of_the_user(limit, "Another report.")
        copy, = self.take(reader)
        self.assertTrue(copy["text"].endswith("Another report."), copy["text"])
        self.assertIn("The text below is newer and was not sent.", copy["text"])
        self.assertNotIn("Do not resend", copy["text"])

    def test_an_absent_program_keeps_the_claim_of_accepted_words(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        _ = self.add_reader()
        _ = self.words_of_the_user()
        first, = self.calls()
        with mock.patch.object(courier_index, "find_courier", side_effect=courier_index.CourierAbsent("no program")):
            self.assertEqual(self.words_of_the_user().outcome, "pending")
        self.answer(CONFIRMED)
        self.assertEqual(self.words_of_the_user().outcome, "sent")
        call, = self.calls()
        self.assertEqual((call.arguments[0], call.option("--id")), ("status", first.option("--id")))

    def test_output_with_wrong_bytes_is_no_result(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        _ = self.program.write_text(f"#!{sys.executable} -IS\nimport sys\nsys.stdin.read()\nsys.stdout.buffer.write(b'\\xff\\n')\n")
        self.assertEqual(self.send_report("--key", KEY).outcome, "pending")
        self.assertTrue(self.claimed())

    def test_the_message_log_has_one_line(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        for answer, outcome in ((SAVED, "kept"), (REFUSED, "kept"), (FAILED, "kept"), (UNCERTAIN, "pending")):
            with self.subTest(answer=answer.text):
                self.answer(answer)
                with mock.patch.object(send, "log", wraps=send.log) as log:
                    self.assertEqual(self.send_report().outcome, outcome)
                call = log.call_args
                self.assertEqual(log.call_count, 1)
                self.assertEqual((cast(send.Message, call.args[0]).to, cast(send.Result, call.args[1]).outcome),
                                 (OWNER_KEY, outcome))
        self.assertEqual(self.queued(MEMBER), [])

    def test_a_new_id_has_the_time(self) -> None:
        with mock.patch.object(time, "time_ns", return_value=1_700_000_000_123_456_789):
            first, second = courier_send.new_send_id(), courier_send.new_send_id()
        self.assertEqual((first[:13], second[:13]), ("018bcfe5-687b", "018bcfe5-687b"))
        self.assertNotEqual(first, second)
