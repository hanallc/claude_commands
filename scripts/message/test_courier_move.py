"""Test the commands that stop and start a mailbox of cargo-courier, and the mail that comes back to send.py."""
from __future__ import annotations

from datetime import UTC, datetime
import io
import json
from pathlib import Path
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from typing import override
import unittest
from unittest import mock
import uuid

from scripts.message import courier_move, review_hold, send, send_result
from scripts.message.courier_move import CourierMessage, CourierMoveFailed, MessageState
from scripts.message.send_test_support import setUpModule as setUpModule
from scripts.message.test_courier_guard import BODY, MEMBER
from scripts.message.test_courier_send import WORDS, CourierSendFixture
from scripts.production import courier_index, mailbox_transfer, staff

MAILBOX = "staff-recipient"
SENT = datetime(2026, 12, 25, 3, 12, tzinfo=UTC)
IDS = ("019b3a40-4250-7000-8000-000000000001", "019b3a40-4250-7000-8000-000000000002", "019b3a40-4250-7000-8000-000000000003")
SENDER = {"name": "Writer", "identity": {"kind": "staff", "staff_id": "writer", "native_id": "session:writer"}}
# cargo-courier writes these line ends without an escape.
TEXT = f"{BODY}\N{LINE SEPARATOR}Next line.\N{NEXT LINE}Last line."
# The program saves its arguments and gives the next answer. The last answer stays.
PROGRAM = """#!{python} -IS
import json, pathlib, sys
root = pathlib.Path({root!r})
with (root / "calls").open("a") as calls:
    print(json.dumps(sys.argv[1:]), file=calls)
answers = json.loads((root / "answers").read_text())
(root / "answers").write_text(json.dumps(answers[1:] or answers))
code, text = answers[0]
print(text, end="", file=sys.stderr if code else sys.stdout)
sys.exit(code)
"""


def write_list(**counts: int) -> str:
    """Return the list of a stopped mailbox with one message in each state."""
    waiting = {"id": IDS[0], "from": SENDER, "sender_family": "claude", "to": "staff:recipient", "address_type": "staff",
               "recipient": "recipient", "reply_route": None, "sent_at": "2026-12-25T03:12:00Z", "priority": "urgent", "body": TEXT}
    unknown = {"name": "a program", "identity": {"kind": "unavailable", "reason": "no session"}}
    # cargo-courier gives a null sender if the file of the message is not readable.
    lines = [
        {"form": 1, "mailbox": MAILBOX, "generation": 3, "waiting": 1, "uncertain": 1, "failed": 4, **counts},
        {"kind": "waiting", "message": waiting},
        *({"kind": kind, "id": identity, "from": sender, "sender_key": key, "priority": "routine", "sent_at": "2026-12-25T03:12:00Z"}
          for kind, identity, sender, key in (
              ("uncertain", IDS[1], unknown, "name:sha256:00ff"), ("failed", IDS[2], None, "name:sha256:00ff"),
              ("failed", IDS[2], None, "staff:writer"), ("failed", IDS[2], None, "session:writer"),
              ("failed", IDS[2], None, "codex:writer"))),
    ]
    return "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)


class CourierMoveTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        program = self.root / "cargo-courier"
        _ = program.write_text(PROGRAM.format(python=sys.executable, root=str(self.root)))
        program.chmod(0o755)
        _ = self.enterContext(mock.patch.object(courier_index, "find_courier", return_value=str(program)))
        _ = self.enterContext(mock.patch.object(courier_move, "STOP_PAUSE_SECONDS", 0))

    def answer(self, *answers: tuple[int, str]) -> None:
        (self.root / "calls").unlink(missing_ok=True)
        _ = (self.root / "answers").write_text(json.dumps(answers))

    def calls(self) -> list[str]:
        return (self.root / "calls").read_text().splitlines()

    def test_a_stop_repeats_until_the_list_is_complete(self) -> None:
        full = write_list()
        cut = full.removesuffix("\n").rpartition("\n")[0] + "\n"
        self.answer((5, "a delivery is open"), (0, cut), (0, full[:-20]), (0, ""), (0, full))
        self.assertEqual(courier_move.stop_mailbox(MAILBOX), [
            CourierMessage(MessageState.WAITING, uuid.UUID(IDS[0]).hex, "Writer", "writer", "session:writer", SENT, True, TEXT),
            CourierMessage(MessageState.UNCERTAIN, uuid.UUID(IDS[1]).hex, "a program", "", "", SENT, False),
            *(CourierMessage(MessageState.FAILED, uuid.UUID(IDS[2]).hex, name, staff_id, native_id, SENT, False)
              for name, staff_id, native_id in (("an unknown sender", "", ""), ("staff:writer", "writer", ""),
                                                ("session:writer", "", "session:writer"), ("codex:writer", "", "codex:writer")))])
        self.assertEqual(self.calls(), [json.dumps(["move", "stop", "--mailbox", MAILBOX])] * 5)

    def test_a_stop_that_does_not_end_gives_no_list(self) -> None:
        overflow = write_list().replace("2026-12-25T03:12:00Z", "0001-01-01T00:00:00+23:59")
        cases = {"time": ((0, overflow), "not complete"), "open delivery": ((5, ""), "did not end"),
                 "count": ((0, write_list(waiting=2)), "the number of lines"),
                 "form": ((0, write_list(form=2)), "form 2"), "refusal": ((2, "no mailbox"), "exit 2.*no mailbox"),
                 "fault": ((3, "damaged"), "exit 3.*damaged")}
        for name, (answer, cause) in cases.items():
            with (self.subTest(case=name), mock.patch.object(courier_move, "STOP_SECONDS", 0),
                  self.assertRaisesRegex(CourierMoveFailed, cause)):
                self.answer(answer)
                _ = courier_move.stop_mailbox(MAILBOX)
            self.assertEqual(len(self.calls()), 1)

    def test_a_start_needs_a_good_end(self) -> None:
        self.answer((0, ""))
        courier_move.start_mailbox(MAILBOX)
        self.assertEqual(self.calls(), [json.dumps(["move", "start", "--mailbox", MAILBOX])])
        for code, cause in ((5, "again later"), (3, "exit 3.*a fault"), (2, "exit 2.*a fault")):
            with self.subTest(code=code), self.assertRaisesRegex(CourierMoveFailed, cause):
                self.answer((code, "a fault"))
                courier_move.start_mailbox(MAILBOX)


class ReturnedMailTests(CourierSendFixture):
    def test_the_page_sees_the_returned_words_wait_and_then_arrive_after_a_stop(self) -> None:
        self.session("recipient", "Recipient")
        self.set_mailbox()
        self.assertEqual(self.send_report(*WORDS).outcome, "kept")
        call, = self.calls()
        message = CourierMessage(MessageState.WAITING, uuid.UUID(call.option("--id")).hex, "fixture", "", "",
                                 send.now(), True, call.body)
        with send.locked():
            with (redirect_stderr(io.StringIO()) as warning,
                  mock.patch.object(send, "_record_kept_handoff", side_effect=KeyError("last"))):
                send.keep_courier_mail(MEMBER, [message])
            self.assertIn("the page stays open", warning.getvalue())
            row, = self.queued(MEMBER)
            self.assertIsNone(row["key"])
            with mock.patch.object(send, "write_key_states", side_effect=OSError("stop")), self.assertRaises(OSError):
                send.keep_courier_mail(MEMBER, [message])
            self.assertEqual(len(self.queued(MEMBER)), 1)
            send.keep_courier_mail(MEMBER, [message])
        self.clear_mailbox()
        waiting = self.send_report(*WORDS)
        self.assertEqual((waiting.outcome, send.result_wait(waiting)), ("skipped", send_result.HandoffWait.QUEUED))
        self.assertEqual(self.relayed, [])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(send.main(["deliver-kept", MEMBER]), 0)
        arrived = self.send_report(*WORDS)
        self.assertEqual((arrived.outcome, send.result_wait(arrived), arrived.not_arrived), ("skipped", None, ""))
        self.assertEqual([delivery.text for delivery in self.relayed], [BODY])
        self.assertEqual((self.queued(MEMBER), self.calls()), ([], []))

    def test_send_py_delivers_the_returned_mail_with_its_sender(self) -> None:
        self.session("recipient", "Recipient")

        def give_back(member: staff.StaffRow, owner: staff.MailboxOwner) -> staff.StaffRow:
            self.assertIs(owner, staff.MailboxOwner.SEND_PY)
            self.clear_mailbox()
            return self.staff_rows[member.id]

        def deliver(identity: staff.StaffId) -> bool:
            self.assertEqual(identity, MEMBER)
            self.assertEqual(send.main(["deliver-kept", MEMBER]), 0)
            return True

        for identity, urgent in ((IDS[0], False), (IDS[1], True)):
            with self.subTest(urgent=urgent):
                self.set_mailbox()
                message = CourierMessage(MessageState.WAITING, uuid.UUID(identity).hex, "Writer", "", "session:writer",
                                         send.now(), urgent, BODY)
                with send.locked():
                    with (redirect_stderr(io.StringIO()) as warning,
                          mock.patch.object(send, "read_key_states", side_effect=OSError("unreadable keys"))):
                        send.keep_courier_mail(MEMBER, [message])
                    self.assertIn("the page stays open", warning.getvalue())
                    self.assertEqual(len(self.queued(MEMBER)), 1)
                    send.keep_courier_mail(MEMBER, [message])
                self.assertEqual(len(self.queued(MEMBER)), 1)

                with (redirect_stdout(io.StringIO()), mock.patch.object(staff, "set_mailbox_owner", side_effect=give_back),
                      mock.patch.object(review_hold, "start_kept_delivery", side_effect=deliver)):
                    _ = mailbox_transfer.rollback(MEMBER)
                self.assertEqual(self.queued(MEMBER), [])
                delivery, = self.relayed
                self.relayed.clear()
                self.assertEqual(delivery.urgent, urgent)
                self.assertEqual((delivery.text, delivery.shown_sender, delivery.stamp), (BODY, "Writer", send.ClaudeSender("writer")))
