"""Test the move of unread Codex messages to a staff member. All state is in fixture folders."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import io
import json
import socket
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.message import codex_daemon, review_hold, send, switch_queue
from scripts.message.codex_test_support import FakeDaemon, receive_frame, reply
from scripts.message.send_test_support import SendFixture
from scripts.message.send_test_support import setUpModule as setUpModule
from scripts.production import staff

THREAD = "source-thread"
MEMBER = staff.StaffId("recipient")
FIRST = switch_queue.QueuedInput("message-1", "Report one.\nSender native id: session:id-1\nSent: 10:00 +07\nBody one.")
GROUP = switch_queue.QueuedInput("message-review-2", "\n".join((
    "2 kept messages", "Sender native id: unavailable", "Sent: 10:01 +07", "",
    "Queued message 1 of 2, from a:", "Sender native id: session:id-1", "Body two.")))


def queue_row(message_id: str, text: str) -> dict[str, object]:
    return {"clientUserMessageId": message_id, "input": [{"type": "text", "text": text}]}


class SwitchQueueTests(SendFixture):
    home: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    wakes: list[staff.StaffId]  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.home = self.root / "source-home"
        (self.home / "app-server-control").mkdir(parents=True)
        self.wakes = []

        def wake(identity: staff.StaffId, *, timer: bool = False) -> bool:
            del timer
            self.wakes.append(identity)
            return True

        _ = self.enterContext(mock.patch.object(review_hold, "start_kept_delivery", side_effect=wake))

    def daemon(self, queue: list[dict[str, object]], turns: list[dict[str, object]] | None = None) -> FakeDaemon:
        def conversation(connection: socket.socket) -> None:
            reply(connection, receive_frame(connection), {})
            self.assertEqual(receive_frame(connection)["method"], "initialized")
            for method, data in (("thread/queue/list", queue), ("thread/turns/list", turns)):
                if data is None:
                    return
                request = receive_frame(connection)
                self.assertEqual(request["method"], method)
                reply(connection, request, {"data": data})

        return FakeDaemon(codex_daemon.account_daemon(self.home).socket, conversation)

    def rows(self) -> list[send.QueuedMessage]:
        return send.read_queue(send.queue_path(send.staff_queue_key(MEMBER)))

    def read(self, queue: list[dict[str, object]]) -> tuple[switch_queue.QueuedInput, ...]:
        with self.daemon(queue):
            entries = switch_queue.read_source_queue(self.home, THREAD)
        assert isinstance(entries, tuple)
        return entries

    def test_two_queued_messages_arrive_once_each(self) -> None:
        self.session("recipient", "Recipient")
        entries = self.read([queue_row(FIRST.message_id, FIRST.text), queue_row(GROUP.message_id, GROUP.text)])
        self.assertEqual(entries, (FIRST, GROUP))
        saved = cast(list[object], json.loads(json.dumps([entry.to_json() for entry in entries])))
        entries = tuple(map(switch_queue.QueuedInput.from_json, saved))
        switch_queue.keep_for_member(MEMBER, entries)
        self.assertEqual(self.wakes, [MEMBER])
        for _ in entries:
            self.assertEqual(send.deliver_kept(MEMBER), 0)
        self.assertEqual(self.rows(), [])
        # A repeat after the delivery adds no copy.
        switch_queue.keep_for_member(MEMBER, entries)
        self.assertEqual(self.rows(), [])
        texts = [send.agent_text(message, via_relay=True) for message in self.relayed]
        self.assertEqual(len(texts), 2)
        for text, entry in zip(texts, entries):
            tag = f" · Delivery ID: {send.text_hash(entry.message_id)[:32]}"
            self.assertEqual(text.count(tag), 1)
            lines = [line for line in text.replace(tag, "").splitlines() if not line.startswith("Shown sender: ")]
            self.assertEqual(lines, entry.text.splitlines())

    def test_a_repeat_before_delivery_adds_no_copy(self) -> None:
        for _ in range(2):
            switch_queue.keep_for_member(MEMBER, (FIRST, GROUP))
        self.assertEqual([row["text"].splitlines()[-1] for row in self.rows()], ["Body one.", "Body two."])

    def test_a_kept_group_settles_the_receipt_of_its_sender(self) -> None:
        target = send.CodexBatchQueueTarget(thread=THREAD, message_id=GROUP.message_id, text=GROUP.text,
                                            socket=str(codex_daemon.account_daemon(self.home).socket))
        with mock.patch.object(send, "codex_batch_pane_received", return_value=codex_daemon.BatchReceipt.ABSENT):
            self.assertIs(send.codex_batch_queue_received(target, timeout=1), codex_daemon.BatchReceipt.ABSENT)
            switch_queue.keep_for_member(MEMBER, (GROUP,))
            self.assertIs(send.codex_batch_queue_received(target, timeout=1), codex_daemon.BatchReceipt.RECEIVED)

    def test_messages_in_a_turn_or_in_the_queue_are_left_out(self) -> None:
        missing = switch_queue.QueuedInput("message-3", "Report three.")
        turn: dict[str, object] = {"items": [
            {"type": "userMessage", "clientId": FIRST.message_id, "content": [{"type": "text", "text": FIRST.text}]}]}
        with self.daemon([queue_row(GROUP.message_id, GROUP.text)], [turn]):
            self.assertEqual(switch_queue.without_received(self.home, THREAD, (FIRST, GROUP, missing)), (missing,))

    def test_the_transcript_answers_when_no_daemon_runs(self) -> None:
        def received(target: send.CodexBatchPaneTarget, *, final: bool) -> codex_daemon.BatchReceipt:
            self.assertTrue(final)
            return (codex_daemon.BatchReceipt.RECEIVED if target["text"] == FIRST.text
                    else codex_daemon.BatchReceipt.ABSENT)

        with (mock.patch.object(send, "codex_batch_pane_received", side_effect=received),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(switch_queue.without_received(self.home, THREAD, (FIRST, GROUP)), (GROUP,))
        self.assertIn("transcript only", errors.getvalue())

    def test_no_daemon_gives_an_empty_queue(self) -> None:
        self.assertEqual(switch_queue.read_source_queue(self.home, THREAD), ())
        with socket.socket(socket.AF_UNIX) as stopped:
            stopped.bind(str(codex_daemon.account_daemon(self.home).socket))
        self.assertEqual(switch_queue.read_source_queue(self.home, THREAD), ())

    def test_a_failed_read_is_unreadable(self) -> None:
        def conversation(connection: socket.socket) -> None:
            _ = receive_frame(connection)

        with FakeDaemon(codex_daemon.account_daemon(self.home).socket, conversation):
            self.assertEqual(switch_queue.read_source_queue(self.home, THREAD),
                             switch_queue.QueueUnreadable("daemon closed the connection"))

    def test_other_parts_keep_a_name_and_typed_text_gets_an_id(self) -> None:
        parts: list[dict[str, object]] = [{"type": "text", "text": "See this."}, {"type": "localImage", "path": "/fixture/a.png"},
                                          {"type": "image", "url": "data:image/png;base64,AAAA"}]
        entry, = self.read([{"input": parts}])
        self.assertEqual(entry.text, "See this.\n[localImage: /fixture/a.png]\n[image: the embedded data did not move]")
        self.assertTrue(entry.message_id.startswith("typed-"))

    def test_a_message_to_a_fenced_live_member_waits_for_the_new_session(self) -> None:
        self.session("recipient", "Recipient")
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(row, ownership=staff.RecordedOwnership(1, "claude", send.machine(), True))
        for address in ("Recipient", send.staff_queue_key(row.id)):
            options = send.parse(["--here", "--to", address, "--from", "Sender", "--text", "Report to " + address])
            with mock.patch.object(send, "keep_for_reader", return_value=send.Result("kept", "Saved")):
                self.assertEqual(send.send(options).outcome, "kept")
        self.assertEqual(self.relayed, [])
        self.assertEqual(len(self.rows()), 2)
        self.staff_rows["recipient"] = row
        self.assertEqual(send.deliver_kept(MEMBER), 0)
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.relayed), 1)
        for address in ("Recipient", send.staff_queue_key(row.id)):
            self.assertIn("Report to " + address, self.relayed[0].text)

    def review_words(self, address: str, key: str) -> send.Result:
        return send.send(send.parse([
            "--here", "--to", address, "--from", "Sender", "--review-delivery", "--key", key, "--recipient-key", MEMBER,
            "--repeat-minutes", "52560000", "--urgent", "--text", "Words for " + address]))

    def test_the_words_of_the_user_arrive_while_the_live_member_is_fenced(self) -> None:
        self.session("recipient", "Recipient")
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(row, ownership=staff.RecordedOwnership(1, "claude", send.machine(), True))
        for address in ("session:recipient", send.staff_queue_key(row.id)):
            with self.subTest(address=address):
                self.assertEqual(self.review_words(address, "review:" + address).outcome, "sent")
                self.assertIn("Words for " + address, self.relayed[-1].text)
        self.assertEqual(len(self.relayed), 2)
        self.assertEqual(self.rows(), [])

    def test_the_words_of_the_user_reach_the_new_session_after_a_switch(self) -> None:
        self.session("recipient", "Recipient")
        row = self.staff_rows["recipient"]
        self.staff_rows["recipient"] = replace(row, ownership=staff.RecordedOwnership(1, "claude", send.machine(), True))
        (self.root / "sessions" / "recipient.json").unlink()
        self.assertEqual(self.review_words(send.staff_queue_key(row.id), "review:switch").outcome, "queued")
        self.assertEqual(self.relayed, [])
        self.assertEqual(len(self.rows()), 1)
        self.session("successor", "Successor")
        _ = self.staff_rows.pop("successor")
        self.staff_rows["recipient"] = replace(row, current_session=staff.StaffId("successor"))
        self.assertEqual(send.deliver_kept(MEMBER), 0)
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.relayed), 1)
        self.assertIn("Words for ", self.relayed[0].text)


if __name__ == "__main__":
    _ = unittest.main()
