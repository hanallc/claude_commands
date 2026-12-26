"""Move the mailbox of a staff member between send.py and cargo-courier, on a private record and message folder."""
from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread
from typing import override
from unittest.mock import patch

from scripts.accounts import moves
from scripts.agents import remote
from scripts.lib import atomic_file, boot_identity, file_lock, peer_reach, transcripts
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import courier_move, mailbox_guard, review_hold, send, sessions, switch_queue
from scripts.message.test_review_hold import write_legacy_hold
from scripts.production import courier_index, mailbox_transfer, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member, save_unread_request

PROGRAM = "/fixture/cargo-courier"
BODY = "Saved report."
ENTRY = "0123456789abcdef0123456789abcdef"
SOCKET = "/fixture/courier.sock"
# The real record refuses a session ID of a fixture backend.
SESSION = "019b3a40-4250-7000-8000-000000000001"
LATER_SESSION = "019b3a40-4250-7000-8000-000000000002"
UNIT_SESSION = "019b3a40-4250-7000-8000-000000000003"
READER_SESSION = "019b3a40-4250-7000-8000-000000000004"
RowEdit = Callable[[staff.StaffRow], staff.StaffRow]


class MailboxTransferTests(StaffTestCase):
    member: staff.StaffRow = staff.StaffRow(staff.StaffId("absent"), "unit", "absent", staff.StaffRoot(),
                                            current_session=staff.StaffId("absent"))
    transcript: Path = Path()
    peer: Path = Path()
    # The messages of each mailbox in cargo-courier.
    tool: dict[str, list[courier_move.CourierMessage]] = {}
    started: list[str] = []
    stopped: list[str] = []

    @override
    def setUp(self) -> None:
        super().setUp()
        self.bind_message_state()
        _ = self.enterContext(patch.object(shutil, "which", return_value=PROGRAM))
        self.tool = {}
        self.started = []
        self.stopped = []
        _ = self.enterContext(patch.object(courier_move, "start_mailbox", side_effect=self.started.append))
        _ = self.enterContext(patch.object(courier_move, "stop_mailbox", side_effect=self.stop_mailbox))
        _ = self.enterContext(patch.object(review_hold, "start_kept_delivery"))
        _ = self.enterContext(patch.object(sessions, "live_sessions", return_value=[]))
        self.transcript = self.root / f"{SESSION}.jsonl"
        _ = self.transcript.write_text("{}\n")
        _ = self.enterContext(patch.object(send, "unread_sources", return_value=[self.transcript]))
        self.peer = self.root / "peer-messages"
        _ = self.enterContext(patch.object(peer_reach, "run", side_effect=self.run_on_peer))
        _ = self.enterContext(patch.object(moves, "store_file", return_value=self.root / "accounts/moves.jsonl"))
        self.set_route("claude", "on")
        reader = fixture_member("producer", name="reader", runtime_id=READER_SESSION)
        _ = staff.move_duty(staff.Duty.MESSAGE_OWNER_NOTICES, reader.id)
        row = fixture_member("showrunner", name="courier", runtime_id=SESSION)
        self.member = self.change(row.id, self.make_transferable)

    @contextmanager
    def peer_state(self) -> Generator[None]:
        """Use the message folders of the other machine."""
        with (patch.object(review_hold, "message_state_directory", return_value=self.peer), patch.object(send, "STATE", self.peer),
              patch.object(review_hold, "_review_root", return_value=self.peer / "reviews")):
            yield

    def run_on_peer(self, _host: str, command: Sequence[str], _call: object) -> peer_reach.Reply:
        """Run the program of the SSH call here, on the message folders of the other machine."""
        program, *names = shlex.split(command[0])[2:]
        with redirect_stdout(io.StringIO()) as output, patch.object(sys, "argv", ["-c", *names]), self.peer_state():
            try:
                exec(program, {})
            except (AttributeError, LookupError, OSError) as error:
                return 1, "", str(error)
        return 0, output.getvalue(), ""

    def give_to_session(self) -> None:
        """Add a message of send.py that waits in the input of the session."""
        text = (f'<cross-session-message from-name="relay/Writer">\n{BODY}\nSender native id: unavailable'
                f'\nShown sender: Writer\nSent: 09:12 +07 · Delivery ID: {ENTRY}\n</cross-session-message>')
        with self.transcript.open("a") as stream:
            print(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}), file=stream)

    def set_route(self, family: str, value: str) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "send.conf", f"courier.route.{family}={value}")

    def make_transferable(self, row: staff.StaffRow) -> staff.StaffRow:
        return replace(row, home=staff.SessionHome(Path("/fixture/.claude")), unknown_fields={"later-field": 7},
                       doc=staff.LiveDoc("natedev", Path("/fixture/courier.md")))

    def change(self, identity: staff.StaffId, edit: RowEdit) -> staff.StaffRow:
        """Write one row to the record. The staff writer does not store a change of an unknown field."""
        record = staff.snapshot()
        rows = [edit(row) if row.id == identity else row for row in record.rows]
        _ = self.write_document({"schema": record.schema, "rows": [row.to_json() for row in rows]})
        return next(row for row in rows if row.id == identity)

    def fields(self) -> dict[str, object]:
        row = staff.local_snapshot().by_id(self.member.id)
        assert row is not None
        return dict(row.to_json())

    def transfer(self, command: str, member: str = "courier", *options: str) -> tuple[int, str]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(output):
            code = mailbox_transfer.main([command, member, *options])
        return code, output.getvalue()

    def stop_mailbox(self, mailbox: str) -> list[courier_move.CourierMessage]:
        # cargo-courier stops a mailbox that does not exist, and its list is empty.
        self.stopped.append(mailbox)
        return self.tool.get(mailbox, [])

    def save_in_courier(self, mailbox: str, *messages: courier_move.CourierMessage) -> None:
        self.tool[mailbox] = list(messages)
        courier_index.pending_folder(mailbox).mkdir(parents=True, exist_ok=True)

    def courier_message(self, state: courier_move.MessageState, text: str = "", sender: staff.StaffId | str = "", *,
                        is_urgent: bool = False) -> courier_move.CourierMessage:
        return courier_move.CourierMessage(state, uuid.uuid4().hex, "Writer", sender, "", send.now(), is_urgent, text)

    def take_mail(self) -> str:
        code, output = self.transfer("rollback", "courier", "--take-mail")
        self.assertEqual(code, 0, output)
        self.assertNotIn("mailbox", self.fields())
        return output

    def saved_mail(self, member: staff.StaffId) -> list[str]:
        return [entry["text"] for entry in send.read_queue(send.queue_path(send.staff_queue_key(member)))]

    def stops(self) -> list[courier_index.MailboxStop | None]:
        return [courier_index.read_stop(staff.record_path(), mailbox) for mailbox in staff.courier_mailboxes(self.member)]

    def assert_refused(self, *causes: str, member: str = "courier") -> None:
        before = self.staff_state()
        code, output = self.transfer("start", member)
        self.assertEqual(code, 2, output)
        line, = output.splitlines()
        for cause in causes:
            self.assertIn(cause, line)
        self.assertEqual(self.staff_state(), before)

    def keep(self) -> None:
        """Save one waiting message in the old mailbox."""
        key = send.staff_queue_key(self.member.id)
        send.enqueue(send.Message(key, "fixture", "", BODY, None), "busy", send.now(),
                     recipient=send.StableRecipient(key), kept_after_busy=True)

    def write_row(self, name: str, **fields: object) -> None:
        path = send.STATE / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"to": "", "text": BODY, **fields}) + "\n")

    def test_start_and_rollback_change_only_the_mailbox_field(self) -> None:
        reader = staff.require_duty_holder(staff.snapshot(), staff.Duty.MESSAGE_OWNER_NOTICES)
        self.write_row("queue/reader.jsonl", to=f"staff:{reader.id}")
        self.write_row("queue/user.jsonl", to="user")
        # The outbox of a transferred member waits for cargo-courier.
        self.write_row("queue/outbox.jsonl", to=f"staff:{send.COURIER_OUTBOX}{reader.id}")
        old = self.fields()
        code, output = self.transfer("start")
        self.assertEqual((code, output), (0, f"courier ({self.member.id}): cargo-courier owns the mailbox\n"))
        self.assertEqual(self.fields(), {**old, "mailbox": "cargo-courier"})
        after = self.staff_state()
        self.set_route("claude", "off")
        self.assertEqual(self.transfer("start", self.member.id)[0], 0)
        self.assertEqual(self.staff_state(), after)
        code, output = self.transfer("rollback")
        self.assertEqual((code, self.fields()), (0, old))
        _, stays = output.splitlines()
        self.assertIn("delivers it when the member is active and the route is on", stays)
        self.assertIn("starts only the work that is due", stays)
        for name in staff.courier_mailboxes(self.member):
            self.assertIn(f"cargo-courier/mailboxes/{name}/pending", stays)
            self.assertIn(f"cargo-courier wake --mailbox {name}", stays)
        after = self.staff_state()
        self.assertEqual(self.transfer("rollback")[0], 0)
        self.assertEqual(self.staff_state(), after)
        self.set_route("claude", "on")
        # No staff member has these addresses.
        rows = {send.STATE / "queue/staff_other.jsonl": "staff:other", send.STATE / "queue/session.jsonl": f"session:{LATER_SESSION}",
                self.peer / "queue/codex.jsonl": f"codex:{UNIT_SESSION}"}
        for path, address in rows.items():
            self.write_row(str(path), to=address, stable_recipient=address)
        for owns in ("owns", "already owns"):
            with self.subTest(owner=owns):
                code, output = self.transfer("start")
                self.assertEqual(code, 0, output)
                result, line = output.splitlines()
                self.assertEqual(result, f"courier ({self.member.id}): cargo-courier {owns} the mailbox")
                self.assertIn("Messages with an address that no staff member has now: 3, in ", line)
                for path in rows:
                    self.assertIn(str(path), line)
                self.assertIn(f"codex.jsonl on {remote.other_machine()}", line)

    def test_start_refuses_a_member_that_cannot_move(self) -> None:
        row = self.member
        cases: dict[str, tuple[str, RowEdit]] = {
            "unknown owner": ("unknown mailbox owner: 'other'", lambda row: replace(row, unknown_fields={"mailbox": "other"})),
            "other machine": ("another machine: mac", lambda row: replace(row, doc=staff.LiveDoc("mac", Path("/fixture/doc")))),
            "no machine": ("names no machine", lambda row: replace(row, doc=staff.DocUnfilled())),
            "unknown family": ("Claude or Codex", lambda row: replace(row, home=staff.HomeUnknown())),
            "route off": ("courier.route.codex in send.conf is not on",
                          lambda row: replace(row, home=staff.SessionHome(self.root / ".codex"))),
            "paused": ("the member is paused. Run `agents resume courier` first",
                       lambda row: replace(row, paused=staff.Paused("2026-12-25T00:00:00+00:00", "fixture", "fixture"))),
        }
        for name, (cause, edit) in cases.items():
            with self.subTest(refusal=name):
                _ = self.change(row.id, lambda _row, edit=edit: edit(row))
                self.assert_refused(f"courier ({row.id})", cause)
                if name == "other machine":
                    code, output = self.transfer("rollback", "courier", "--take-mail")
                    self.assertEqual(code, 2, output)
                    self.assertIn("Run the command on mac", output)
                    self.assertEqual((self.stopped, self.stops()), ([], [None, None]))
        _ = self.change(row.id, lambda _row: row)
        with self.subTest(refusal="absent program"), patch.object(shutil, "which", return_value=None):
            self.assert_refused(f"courier ({row.id})", "cargo-courier is not found")
        with (self.subTest(refusal="no answer of the other machine"),
              patch.object(peer_reach, "run", return_value=(255, "", "ssh: no route"))):
            self.assert_refused(f"courier ({row.id})", f"{remote.other_machine()} did not answer", "ssh: no route")

        def run_an_older_copy(host: str, command: Sequence[str], call: object) -> peer_reach.Reply:
            with patch.object(review_hold, "scan_director_batches", side_effect=AttributeError("no scan_director_batches")):
                return self.run_on_peer(host, command, call)

        with self.subTest(refusal="older copy on the other machine"), patch.object(peer_reach, "run", side_effect=run_an_older_copy):
            self.assert_refused(f"{remote.other_machine()} did not answer", "no scan_director_batches")
        with self.subTest(refusal="not the authority"), patch.object(staff, "is_owner", return_value=False):
            self.assert_refused("not the staff authority")
        with self.subTest(refusal="no row"):
            self.assert_refused("nobody", "unlisted", member="nobody")
        worker = fixture_member("worker", name="impl", parent=row.id)
        with self.subTest(refusal="worker"):
            self.assert_refused(f"impl ({worker.id})", "the row is a worker", member=worker.id)

    def test_one_reader_of_failed_messages_stays_with_send_py(self) -> None:
        reader = staff.require_duty_holder(staff.snapshot(), staff.Duty.MESSAGE_OWNER_NOTICES)
        _ = self.change(reader.id, self.make_transferable)
        _ = self.change(self.member.id, lambda row: replace(row, duties=(staff.Duty.UNROUTED_ALERTS,)))
        cause = "Give the duty message-owner-notices or unrouted-alerts to a member whose mailbox stays with send.py"
        self.assertEqual(self.transfer("start")[0], 0)
        self.assert_refused(f"reader ({reader.id})", cause, member="reader")
        self.assertEqual(self.transfer("rollback")[0], 0)
        self.assertEqual(self.transfer("start", "reader")[0], 0)
        self.assertEqual(self.transfer("rollback", "reader")[0], 0)
        _ = self.change(reader.id, lambda row: replace(row, duties=()))
        _ = self.change(self.member.id, lambda row: replace(
            row, duties=(staff.Duty.MESSAGE_OWNER_NOTICES, staff.Duty.UNROUTED_ALERTS)))
        self.assert_refused(f"courier ({self.member.id})", cause)

    def test_start_refuses_each_form_of_saved_mail(self) -> None:
        row, session = self.member, self.member.current_session
        paused = staff.Paused("2026-12-25T00:00:00+00:00", "fixture", "fixture")
        resume = paused.resume_key(row.id)

        def file(path: Path, text: str = BODY, encoding: str = "utf-8") -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(text, encoding)

        def group(key: review_hold.BatchRecipientKey) -> None:
            _ = write_legacy_hold(key.state_path, send.now().timestamp())

        def save_on_peer(save: Callable[[], None]) -> None:
            with self.peer_state():
                save()

        def attempt(recipient: str, age: float, **fields: object) -> None:
            started = (send.now() - timedelta(seconds=age)).isoformat()
            send.STATE.mkdir(parents=True, exist_ok=True)
            _ = (send.STATE / "keys.json").write_text(json.dumps({"report": {"last": {recipient: started}, "pending": {
                recipient: {"started": started, "limit_seconds": 60, **fields}}}}))

        def published() -> None:
            attempt(f"session:{session}", 600, postmaster={"stage": "publishing", "entry_id": ENTRY, "owner_pid": 1,
                                                           "owner_start": "gone"})
            self.write_row(f"postmaster/outbox/{ENTRY}.json")

        def resume_message() -> None:
            _ = self.change(row.id, lambda row: replace(row, resume_pending=staff.ResumePending(resume, paused)))

        def old_pause_file() -> None:
            _ = self.change(row.id, lambda row: replace(row, paused=paused))
            file(review_hold.PauseFiles(row.id, resume).sealed_path.with_suffix("").with_suffix(".held.md"))

        def open_move() -> None:
            _ = moves.queue_member_move(row.id, moves.MemberMoveRequest("operation", "revision", "claude-2"))

        def relay_reply(sender: str) -> None:
            self.write_row(reply, to=relay_socket, relay_sender=sender)

        def on_peer(path: str, saved: object) -> None:
            file(self.peer / path, json.dumps(saved) + "\n")

        host = remote.other_machine()
        peer_row, reply, request = f"queue/peer_{ENTRY}.jsonl", f"unresolved-replies/{ENTRY}.jsonl", f"releases/{ENTRY}.json"
        relay_socket = "uds:/fixture/cc-socks/5.sock"
        on_other = f"{host} has saved mail for the member"
        by_hand = "A person must read it, send it again and remove the row"
        damaged_reply = "is damaged. A person must read it and remove it"
        cases: dict[str, tuple[str, Callable[[], None]]] = {
            "unread request": ("unread request: 1", lambda: save_unread_request(row.id, staff.StaffId(LATER_SESSION))),
            "unread request that waits for the exit": ("unread request: 1", lambda: file(
                send.STATE / request, json.dumps(["deliver-kept", row.id, "--unread", LATER_SESSION, "--after-exit"]))),
            "relay reply": ("unresolved reply: 1", lambda: relay_reply("courier")),
            "relay reply of an unknown member": (f"{ENTRY}.jsonl is not known", lambda: relay_reply("nobody")),
            "unconfirmed": ("(delivered without confirmation: 1). Read the message in", lambda: self.write_row(
                "queue/other.jsonl", to=f"staff:{row.id}", delivered_unconfirmed=True)),
            "unconfirmed Codex": ("No command removes", lambda: self.write_row(
                "queue/other.jsonl", to=f"codex:{session}", delivered_unconfirmed=True)),
            "row on the other machine": (
                f"{on_other} (peer copy: 1). send.py delivers this mail first: {self.peer / peer_row} on {host}",
                lambda: on_peer(peer_row, {"to": f"staff:{row.id}", "peer_host": "natedev"})),
            "damaged row on the other machine": (
                f"{on_other} (peer copy: 1). {self.peer / peer_row} on {host} is damaged. A person must read it",
                lambda: on_peer(peer_row, f"staff:{row.id}")),
            "request on the other machine": (
                f"{on_other} (unread request: 1). send.py delivers this mail first: {self.peer / request} on {host}",
                lambda: on_peer(request, ["deliver-kept", row.id, "--unread", LATER_SESSION])),
            "refused row on the other machine": (
                f"{on_other} (peer copy: 1). No program delivers the message in {self.peer / peer_row} on {host}. {by_hand}",
                lambda: on_peer(peer_row, {"to": f"staff:{row.id}", "stable_recipient": f"peer:{ENTRY}"})),
            "unconfirmed on the other machine": (
                f"(delivered without confirmation: 1). A person must read the message in {self.peer / peer_row} on {host}",
                lambda: on_peer(peer_row, {"to": f"staff:{row.id}", "peer_host": "natedev", "delivered_unconfirmed": True})),
            "relay reply of an unknown member on the other machine": (
                f"{self.peer / reply} on {host} is not known", lambda: on_peer(reply, {"to": relay_socket})),
            "damaged reply on the other machine": (
                f"{self.peer / reply} on {host} {damaged_reply}", lambda: file(self.peer / reply, '{"to": "uds:')),
            "damaged reply": (f"{send.STATE / reply} {damaged_reply}", lambda: file(send.STATE / reply, '{"to": "uds:')),
            "row that is not UTF-8": (f"{send.STATE / peer_row} is damaged. A person must read it", lambda: file(
                send.STATE / peer_row, json.dumps({"to": f"staff:{row.id}", "text": "\xff"}, ensure_ascii=False), "latin-1")),
            "row to the name that is not UTF-8": (f"{send.STATE / peer_row} is damaged. A person must read it", lambda: file(
                send.STATE / peer_row, json.dumps({"to": row.name, "peer_host": host, "text": "\xff"}, ensure_ascii=False), "latin-1")),
            "row to the socket that is not UTF-8": ("queue/other.jsonl is damaged. A person must read it", lambda: file(
                send.STATE / "queue/other.jsonl", json.dumps({"to": f"uds:{SOCKET}", "text": "\xff"}, ensure_ascii=False), "latin-1")),
            "reply that is not UTF-8 on the other machine": (f"{self.peer / reply} on {host} {damaged_reply}", lambda: file(
                self.peer / reply, json.dumps({"to": relay_socket, "relay_sender": "\xff"}, ensure_ascii=False), "latin-1")),
            "refused peer": (f"(peer copy: 1). No program delivers the message in {send.STATE / peer_row}. {by_hand}",
                             lambda: self.write_row(peer_row, to=f"staff:{row.id}", stable_recipient=f"peer:{ENTRY}")),
            "unconfirmed peer": ("No command removes", lambda: self.write_row(
                peer_row, to=f"staff:{row.id}", stable_recipient=f"peer:{ENTRY}", delivered_unconfirmed=True)),
            "row with a receipt": ("queued: 1", lambda: self.write_row(
                "queue/other.jsonl", receipt_message={"to": f"staff:{row.id}"})),
            "open account move": ("the move to claude-2 is still open", open_move),
            "staff queue": ("queued: 1", self.keep),
            "session queue": ("queued: 1", lambda: self.write_row(f"queue/session-{session}.jsonl")),
            "Codex queue": ("queued: 1", lambda: self.write_row(f"queue/codex_{session}.jsonl")),
            "socket row": ("queued: 1", lambda: self.write_row("queue/other.jsonl", to=f"uds:{SOCKET}")),
            "Claude recipient": ("queued: 1", lambda: self.write_row(
                "queue/other.jsonl", claude_recipient={"kind": "conversation", "machine": "natedev", "conversation": session})),
            "damaged row": ("queued: 1", lambda: file(send.STATE / "queue/other.jsonl", f'{{"to": "staff:{row.id}"')),
            "peer": ("(peer copy: 1). send.py delivers this mail first", lambda: self.write_row(
                peer_row, to=f"staff:{row.id}", peer_host=host)),
            "parked peer": ("parked peer copy: 1", lambda: self.write_row(f"queue/parked-peer_{ENTRY}.jsonl",
                                                                          to=f"session:{session}")),
            "reply": ("unresolved reply: 1", lambda: self.write_row(
                reply, to="uds:/fixture/gone.sock", stable_recipient=f"session:{session}")),
            "row to the name in other letters": ("queued: 1", lambda: self.write_row("queue/other.jsonl", to="COURIER")),
            "row to the name in other letters on the other machine": (
                f"{on_other} (peer copy: 1)", lambda: on_peer(peer_row, {"to": "COURIER", "peer_host": "natedev"})),
            "row to an unknown name": (f"The recipient of a message in {send.STATE / 'queue/other.jsonl'} is not known", lambda:
                                       self.write_row("queue/other.jsonl", to="former-name")),
            "group on the other machine": (f"{on_other} (group file: 1)", lambda: save_on_peer(
                lambda: group(review_hold.BatchRecipientKey(row.id)))),
            "pause on the other machine": (f"{on_other} (pause file: 1)", lambda: save_on_peer(
                lambda: file(review_hold.PauseFiles(row.id, resume).path))),
            "claim on the other machine": (f"{on_other} (open claim: 1)", lambda: save_on_peer(
                lambda: attempt(f"staff:{row.id}", 0))),
            "claim of the name in other letters": ("open claim: 1", lambda: attempt("COURIER", 0)),
            "unreadable folder of old reviews": ("the old mailbox is not readable", lambda: file(
                review_hold.LegacyReviewHoldKey(session).state_path.parent / ".staff" / review_hold.BatchRecipientKey(row.id).value)),
            "group": ("group file: 1", lambda: group(review_hold.BatchRecipientKey(row.id))),
            "director group": ("group file: 1", lambda: group(review_hold.BatchRecipientKey.director(session))),
            "old review": ("group file: 1", lambda: group(review_hold.LegacyReviewHoldKey(session))),
            "damaged group": ("not readable", lambda: file(review_hold.BatchRecipientKey(row.id).state_path)),
            "pause": ("pause file: 1", lambda: file(review_hold.PauseFiles(row.id, resume).path)),
            "old pause": ("pause file: 1", old_pause_file),
            "resume": ("resume message: 1", resume_message),
            "claim": ("open claim: 1", lambda: attempt(f"staff:{row.id}", 0)),
            "reservation": ("delivery reservation: 1", published),
        }
        folders = (send.STATE, review_hold.BatchRecipientKey(row.id).state_path.parents[1],
                   review_hold.PauseFiles(row.id, resume).path.parent, review_hold.release_inbox(), self.peer,
                   moves.store_file().parent)
        live = sessions.SessionRecord(pid=1, sessionId=session, name="courier", messagingSocketPath=SOCKET, updatedAt=1, tmux="",
                                      formerNames=[])
        with patch.object(sessions, "live_sessions", return_value=[live]):
            for name, (cause, save) in cases.items():
                with self.subTest(form=name):
                    save()
                    self.assert_refused(f"courier ({row.id})", cause)
                for folder in folders:
                    shutil.rmtree(folder, ignore_errors=True)
                _ = self.change(row.id, lambda _row: row)
            unit = fixture_member("unit", name="mover", parent=row.id, runtime_id=UNIT_SESSION,
                                  worktree=staff.PresentWorktree("natedev", self.root / "mover"))
            _ = self.change(unit.id, lambda unit: replace(unit, home=staff.SessionHome(Path("/fixture/.claude"))))
            with self.subTest(form="relay reply in path form on the other machine"):
                on_peer(reply, {"to": relay_socket, "relay_sender": "courier/mover", "text": BODY})
                self.assert_refused(f"{host} has saved mail for the member (unresolved reply: 1). send.py delivers this mail first: "
                                    + f"{self.peer / reply} on {host}", member="mover")
            shutil.rmtree(self.peer)
            for name in ("courier/mover", "Mover", "mover-unit"):
                with self.subTest(form="row of a unit", name=name):
                    self.write_row("queue/other.jsonl", to=name)
                    self.assert_refused("the old mailbox is not empty (queued: 1)", member="mover")
            on_peer(reply, {"to": relay_socket, "relay_sender": "courier/mover", "text": BODY})
            # The same reply and the same row are no mail for the showrunner of the unit.
            attempt(f"staff:{row.id}", 600)
            _ = fixture_member("showrunner", name="other", runtime_id=LATER_SESSION)
            relay_reply("other")
            on_peer(peer_row, {"to": "staff:other"})
            code, output = self.transfer("start")
            self.assertEqual(code, 0, f"an old attempt and the mail of another member are no mail: {output}")

    def test_start_refuses_an_unreadable_folder_of_saved_mail(self) -> None:
        on_other = f"{remote.other_machine()} did not answer the check for saved mail"
        for state, cause in ((send.STATE, "the old mailbox is not readable"), (self.peer, on_other)):
            for name in ("queue", "unresolved-replies", "releases"):
                folder = state / name
                folder.mkdir(parents=True, exist_ok=True)
                mode = folder.stat().st_mode
                self.addCleanup(folder.chmod, mode)
                with self.subTest(folder=str(folder)):
                    folder.chmod(0)
                    self.assert_refused(f"courier ({self.member.id})", cause, "Permission denied", str(folder))
                folder.chmod(mode)
        self.assertEqual(self.transfer("start")[0], 0, "the folders are readable and empty")

    def test_the_refusal_names_the_command_that_removes_an_unconfirmed_message(self) -> None:
        self.keep()
        path = send.queue_path(send.staff_queue_key(self.member.id))
        entry = send.as_dict(send.loads(path.read_text()))
        _ = path.write_text(json.dumps({**entry, "delivered_unconfirmed": True}) + "\n")
        _code, output = self.transfer("start")
        _, _, command = output.partition("then run: ")
        request = send.parse_retire(shlex.split(command.partition(" (it removes")[0])[2:])
        self.assertEqual(send.retire(request.to, request.identity.sender, request.identity.key), 1)
        self.assertEqual(self.transfer("start")[0], 0)

    def test_start_refuses_mail_that_the_session_did_not_read(self) -> None:
        lock, offsets = send.locked, list[int]()
        lines = transcripts.transcript_lines

        def lock_after_a_delivery() -> object:
            self.give_to_session()
            return lock()

        def read(source: Path, *, offset: int = 0) -> Generator[bytes]:
            offsets.append(offset)
            yield from lines(source, offset=offset)

        size = self.transcript.stat().st_size
        with (self.subTest(message="after the first search"), patch.object(send, "locked", side_effect=lock_after_a_delivery),
              patch.object(transcripts, "transcript_lines", side_effect=read)):
            self.assert_refused("the session did not read all its mail (messages: 1)")
        self.assertEqual(offsets, [0, size], "the message lock covers only the new part of the transcript")
        with self.subTest(message="before the start"), patch.object(send, "locked", side_effect=AssertionError):
            self.assert_refused("the session did not read all its mail (messages: 1)")
        self.set_route("codex", "on")
        _ = self.change(self.member.id, lambda row: replace(row, home=staff.SessionHome(self.root / ".codex")))
        with (self.subTest(message="Codex"), patch.object(
                switch_queue, "read_source_queue", return_value=(switch_queue.QueuedInput(ENTRY, BODY),))):
            self.assert_refused("the session did not read all its mail (messages: 1)")
        with (self.subTest(message="Codex after the first search"), patch.object(
                switch_queue, "read_source_queue", side_effect=[(), (switch_queue.QueuedInput(ENTRY, BODY),)])):
            self.assert_refused("the session did not read all its mail (messages: 1)")

    def test_unread_mail_of_an_exited_session_needs_a_resume(self) -> None:
        self.give_to_session()
        _ = self.change(self.member.id, lambda row: replace(
            row, exited=staff.Exited("2026-12-25T00:00:00+00:00", "fixture", "fixture")))
        self.assert_refused("(messages: 1). The session ended. Run `agents resume courier` first. Start again")

    def test_a_field_written_by_hand_does_not_hide_the_old_mail(self) -> None:
        self.keep()
        _ = self.change(self.member.id, lambda row: replace(row, unknown_fields={"mailbox": "cargo-courier"}))
        self.assert_refused("the old mailbox is not empty (queued: 1)")

    def test_a_start_between_a_new_session_and_its_unread_request_loses_no_message(self) -> None:
        self.give_to_session()
        later = self.root / f"{LATER_SESSION}.jsonl"
        _ = later.write_text("{}\n")
        requests: list[list[str]] = []

        def start_before_the_request(identity: staff.StaffId, previous: staff.StaffId, host: str = "", restarted: str = "") -> None:
            code, output = self.transfer("start")
            self.assertEqual(code, 0, output)
            requests.append(review_hold.unread_command(identity, previous, host, restarted)[2:])

        def sources(session: str) -> list[Path]:
            return [self.transcript if session == SESSION else later]

        with (patch.object(review_hold, "request_unread_delivery", side_effect=start_before_the_request),
              patch.object(send, "unread_sources", side_effect=sources), redirect_stderr(io.StringIO())):
            _ = staff.update_current_session(staff.StaffId(SESSION), staff.StaffId(LATER_SESSION))
            request, = requests
            for _ in range(2):
                self.assertTrue(send.recover_unread(self.member.id, request, [], self.root / "checkpoint"))
        self.assertEqual((self.fields()["current_session"], self.fields()["mailbox"]), (LATER_SESSION, "cargo-courier"))
        reader = staff.require_duty_holder(staff.snapshot(), staff.Duty.MESSAGE_OWNER_NOTICES)
        notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
        self.assertIn(BODY, notice["text"])
        self.assertFalse(send.queue_path(send.staff_queue_key(self.member.id)).exists())

    def test_start_refuses_a_session_change_during_the_check_of_the_other_machine(self) -> None:
        def run_after_a_session_change(host: str, command: Sequence[str], call: object) -> peer_reach.Reply:
            _ = self.change(self.member.id, lambda row: replace(row, current_session=staff.StaffId(LATER_SESSION)))
            return self.run_on_peer(host, command, call)

        with patch.object(peer_reach, "run", side_effect=run_after_a_session_change):
            code, output = self.transfer("start")
        self.assertEqual(code, 2, output)
        self.assertIn("the session or the mailbox owner changed during the check", output)
        self.assertNotIn("mailbox", self.fields())

    def test_start_refuses_a_session_change_before_the_write(self) -> None:
        save = staff.set_mailbox_owner

        def save_after_a_session_change(checked: staff.StaffRow, owner: staff.MailboxOwner) -> staff.StaffRow:
            _ = self.change(checked.id, lambda row: replace(row, current_session=staff.StaffId(LATER_SESSION)))
            return save(checked, owner)

        with patch.object(staff, "set_mailbox_owner", side_effect=save_after_a_session_change):
            code, output = self.transfer("start")
        self.assertEqual(code, 2, output)
        self.assertIn("the session changed during the check", output)
        self.assertNotIn("mailbox", self.fields())

    def test_each_command_refuses_an_owner_change_before_the_write(self) -> None:
        save, fields = staff.set_mailbox_owner, dict[str, object]()

        def save_after_an_owner_change(checked: staff.StaffRow, owner: staff.MailboxOwner) -> staff.StaffRow:
            _ = self.change(checked.id, lambda row: replace(row, unknown_fields=fields))
            return save(checked, owner)

        for command, before, after in (("start", {"mailbox": "cargo-courier"}, {}), ("rollback", {}, {"mailbox": "cargo-courier"})):
            with self.subTest(command=command):
                _ = self.change(self.member.id, lambda row, before=before: replace(row, unknown_fields={**before}))
                fields = {**after}
                with patch.object(staff, "set_mailbox_owner", side_effect=save_after_an_owner_change):
                    code, output = self.transfer(command)
                self.assertEqual(code, 2, output)
                self.assertIn("the mailbox owner changed during the check", output)
                self.assertEqual(self.fields().get("mailbox"), after.get("mailbox"))

    def test_a_send_that_waits_for_the_lock_is_refused_after_the_start(self) -> None:
        save, lock, at_lock = staff.set_mailbox_owner, send.locked, Event()
        refusals: list[mailbox_guard.MailboxNotOwned] = []

        def lock_of_the_sender() -> object:
            at_lock.set()
            return lock()

        def send_report() -> None:
            try:
                self.keep()
            except mailbox_guard.MailboxNotOwned as refusal:
                refusals.append(refusal)

        sender = Thread(target=send_report)

        def save_during_a_send(checked: staff.StaffRow, owner: staff.MailboxOwner) -> staff.StaffRow:
            with file_lock.exclusive(send.STATE / ".lock", wait=False) as message_lock:
                self.assertIs(message_lock, file_lock.LockResult.BUSY)
            with patch.object(send, "locked", side_effect=lock_of_the_sender):
                sender.start()
                self.assertTrue(at_lock.wait(TEST_HANG_GUARD_SECS))
            return save(checked, owner)

        with patch.object(staff, "set_mailbox_owner", side_effect=save_during_a_send):
            self.assertEqual(self.transfer("start")[0], 0)
        sender.join(TEST_HANG_GUARD_SECS)
        refusal, = refusals
        self.assertIn("transferred", str(refusal))
        self.assertFalse(send.queue_path(send.staff_queue_key(self.member.id)).exists())

    def test_a_start_waits_for_the_return_of_mail_and_then_finds_the_saved_message(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        first, last = staff.courier_mailboxes(self.member)
        self.save_in_courier(first, self.courier_message(courier_move.MessageState.WAITING, BODY))
        reached = Event()
        probes: list[file_lock.LockAvailability] = []
        refusals: list[str] = []
        lock = file_lock.exclusive

        def observe(path: Path, *, wait: bool = True) -> object:
            if path.name.startswith("staff.courier.transfer-"):
                probes.append(file_lock.probe_existing_exclusive(path))
                reached.set()
            return lock(path, wait=wait)

        def start() -> None:
            try:
                _ = mailbox_transfer.start(self.member.id)
            except staff.StaffRefused as error:
                refusals.append(str(error))
            finally:
                reached.set()

        other = Thread(target=start)

        def stop(mailbox: str) -> list[courier_move.CourierMessage]:
            if mailbox == last:
                with patch.object(file_lock, "exclusive", side_effect=observe):
                    other.start()
                    self.assertTrue(reached.wait(TEST_HANG_GUARD_SECS))
                self.assertEqual(probes, [file_lock.LockAvailability.HELD])
            return self.stop_mailbox(mailbox)

        with patch.object(courier_move, "stop_mailbox", side_effect=stop):
            _ = self.take_mail()
        other.join(TEST_HANG_GUARD_SECS)
        refusal, = refusals
        self.assertIn("send.py delivers this mail first", refusal)
        self.assertEqual(self.saved_mail(self.member.id), [BODY])
        self.assertEqual(self.stops(), [courier_index.MailboxStop.TAKEN] * 2)

    def test_a_temporary_stop_file_does_not_block_a_start(self) -> None:
        mark = staff.record_path().with_name(courier_index.COURIER_STOPPED) / "session-former"
        mark.parent.mkdir(parents=True, exist_ok=True)
        with atomic_file.prepared_replacement(mark, f"stopping {self.member.id}", mode=0o600) as temporary:
            self.assertEqual(self.transfer("start")[0], 0)
            self.assertTrue(temporary.exists())

    def test_start_lets_the_mailboxes_take_mail_before_the_owner_changes(self) -> None:
        names = list(staff.courier_mailboxes(self.member))

        def refuse(mailbox: str) -> None:
            self.assertNotIn("mailbox", self.fields())
            if mailbox == names[-1]:
                raise courier_move.CourierMoveFailed("an earlier delivery did not end")
            self.started.append(mailbox)

        with patch.object(courier_move, "start_mailbox", side_effect=refuse):
            self.assert_refused("an earlier delivery did not end")
        self.assertEqual(self.started, names[:-1])
        for _ in range(2):
            self.started.clear()
            self.assertEqual(self.transfer("start")[0], 0)
            self.assertEqual(self.started, names)

    def test_the_mail_of_a_faulty_cargo_courier_goes_to_the_old_mailbox_one_time(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        writer = fixture_member("producer", name="writer", runtime_id=UNIT_SESSION)
        state = courier_move.MessageState
        failed, uncertain = self.courier_message(state.FAILED), self.courier_message(state.UNCERTAIN, sender=writer.id)
        first, last = staff.courier_mailboxes(self.member)
        self.save_in_courier(first, self.courier_message(state.WAITING, "One."), uncertain, failed)
        self.save_in_courier(last, self.courier_message(state.WAITING, "Two.", writer.id, is_urgent=True))
        output = self.take_mail()
        self.assertIn("waiting: 2, uncertain: 1, failed: 1", output)
        self.assertIn(f"No program sends a failed message again: {uuid.UUID(failed.id)} from Writer", output)
        self.assertIn(f"no program sends it again: {uuid.UUID(uncertain.id)} from Writer", output)
        rows = send.read_queue(send.queue_path(send.staff_queue_key(self.member.id)))
        self.assertEqual({(row["text"], row.get("urgent", False), row.get("sender_staff_id")) for row in rows},
                         {("One.", False, None), ("Two.", True, writer.id)})
        notice, = self.saved_mail(writer.id)
        self.assertIn("Ask the recipient if it arrived.", notice)
        self.assertEqual(self.stops(), [courier_index.MailboxStop.TAKEN] * 2)
        self.assertIn("waiting: 0, uncertain: 0, failed: 0", self.take_mail())
        self.assertEqual((len(self.saved_mail(self.member.id)), len(self.saved_mail(writer.id))), (2, 1))
        # The member reads its mail, and the next start removes it from cargo-courier.
        send.queue_path(send.staff_queue_key(self.member.id)).unlink()
        self.assertEqual(self.transfer("start")[0], 0)
        self.assertEqual(self.stops(), [None, None])

    def test_a_stop_of_the_program_at_each_step_loses_no_mail_and_makes_no_copy(self) -> None:
        mailbox = staff.courier_mailboxes(self.member)[0]
        failure = OSError("the program stopped")
        steps = {"list": (courier_move, "stop_mailbox"), "store": (send, "keep_courier_mail"), "owner": (staff, "set_mailbox_owner"),
                 "plain rollback": (staff, "set_mailbox_owner")}
        for name, (module, function) in steps.items():
            with self.subTest(step=name):
                self.assertEqual(self.transfer("start")[0], 0)
                self.save_in_courier(mailbox, self.courier_message(courier_move.MessageState.WAITING, name))
                with patch.object(module, function, side_effect=failure):
                    code, output = self.transfer("rollback", "courier", "--take-mail")
                self.assertEqual(code, 2, output)
                self.assertEqual(self.fields()["mailbox"], "cargo-courier")
                if name not in ("owner", "plain rollback"):
                    code, output = self.transfer("start")
                    self.assertEqual(code, 2, output)
                    self.assertIn("mailbox_transfer.py rollback courier --take-mail", output)
                if name == "plain rollback":
                    review_hold.clear_kept_mark(self.member.id)
                    code, output = self.transfer("rollback")
                    self.assertEqual(code, 0, output)
                    self.assertIn("send.py has the mail that waited in cargo-courier", output)
                    self.assertNotIn("stays there", output)
                    self.assertTrue(review_hold.kept_marker(self.member.id).exists())
                else:
                    _ = self.take_mail()
                self.assertEqual(self.saved_mail(self.member.id), [name])
                send.queue_path(send.staff_queue_key(self.member.id)).unlink()

    def test_a_mailbox_that_does_not_exist_is_stopped_too(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        first, last = staff.courier_mailboxes(self.member)
        self.save_in_courier(first)
        _ = self.take_mail()
        self.assertEqual((self.stopped, self.stops()), ([first, last], [courier_index.MailboxStop.TAKEN] * 2))
        self.assertEqual(self.transfer("start")[0], 0)

    def test_an_owner_change_during_the_stop_leaves_the_mail_for_a_second_run(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        first, last = staff.courier_mailboxes(self.member)
        self.save_in_courier(first, self.courier_message(courier_move.MessageState.WAITING, BODY))

        def stop(mailbox: str) -> list[courier_move.CourierMessage]:
            if mailbox == last:
                _ = self.change(self.member.id, lambda row: replace(row, unknown_fields=self.member.unknown_fields))
            return self.stop_mailbox(mailbox)

        with patch.object(courier_move, "stop_mailbox", side_effect=stop):
            code, output = self.transfer("rollback", "courier", "--take-mail")
        self.assertEqual(code, 2, output)
        self.assertIn("the mailbox owner changed during the stop", output)
        self.assertEqual(self.stops(), [courier_index.MailboxStop.STOPPING] * 2)
        self.assertEqual(self.saved_mail(self.member.id), [])
        _ = self.take_mail()
        self.assertEqual(self.saved_mail(self.member.id), [BODY])

    def test_a_failed_message_gives_one_notice_even_if_the_owner_write_stops(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        writer = fixture_member("producer", name="writer", runtime_id=UNIT_SESSION)
        failed = self.courier_message(courier_move.MessageState.FAILED, sender=writer.id)
        self.save_in_courier(staff.courier_mailboxes(self.member)[0], failed)
        with patch.object(staff, "set_mailbox_owner", side_effect=OSError("stop")):
            self.assertEqual(self.transfer("rollback", "courier", "--take-mail")[0], 2)
        self.assertEqual(self.stops(), [courier_index.MailboxStop.TAKEN] * 2)
        _ = self.take_mail()
        notice, = self.saved_mail(writer.id)
        self.assertIn(f"cargo-courier could not deliver message {uuid.UUID(failed.id)}", notice)
        self.assertIn("No program sends it again.", notice)
        self.assertIn("Writer", notice)
        self.assertEqual(self.saved_mail(self.member.id), [])

    def test_a_rollback_names_waiting_mail_of_unknown_conversations_and_leaves_it_there(self) -> None:
        with self.real_record():
            former = (f"session-{LATER_SESSION}", f"codex-{UNIT_SESSION}")
            taken = "session-taken"
            current = f"session-{READER_SESSION}"
            for mailbox in (*former, taken, current, "staff-former"):
                folder = courier_index.pending_folder(mailbox)
                folder.mkdir(parents=True, exist_ok=True)
                _ = (folder / "message").write_text(BODY)
            courier_index.save_stop(staff.record_path(), taken, courier_index.MailboxStop.TAKEN, self.member.id)
            for options in (("--take-mail",), ()):
                with self.subTest(options=options):
                    self.assertEqual(self.transfer("start")[0], 0)
                    if not options:
                        with patch.object(courier_move, "stop_mailbox", side_effect=OSError("stop")):
                            self.assertEqual(self.transfer("rollback", "courier", "--take-mail")[0], 2)
                    code, output = self.transfer("rollback", "courier", *options)
                    self.assertEqual(code, 0, output)
                    line, = [line for line in output.splitlines() if "unknown" in line]
                    self.assertIn("Mail stays in cargo-courier", line)
                    for mailbox in former:
                        self.assertIn(mailbox, line)
                        self.assertNotIn(mailbox, self.stopped)
                        self.assertEqual((courier_index.pending_folder(mailbox) / "message").read_text(), BODY)
                    for mailbox in (current, taken, "staff-former"):
                        self.assertNotIn(mailbox, line)

    def test_a_mailbox_folder_that_is_not_readable_does_not_hide_the_result_of_the_move_back(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        with patch.object(courier_index, "waiting_conversations_without_owner", side_effect=PermissionError("denied")):
            code, output = self.transfer("rollback", "courier", "--take-mail")
        self.assertEqual(code, 0, output)
        self.assertIn("send.py owns the mailbox", output)
        self.assertIn("mail can also wait there: denied", output)

    def test_a_new_conversation_during_the_stop_needs_a_second_run(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        self.save_in_courier(staff.courier_mailboxes(self.member)[1], self.courier_message(courier_move.MessageState.WAITING, "One."))
        later = f"session-{LATER_SESSION}"

        def change_session(mailbox: str) -> list[courier_move.CourierMessage]:
            _ = self.change(self.member.id, lambda row: replace(row, current_session=staff.StaffId(LATER_SESSION)))
            self.save_in_courier(later, self.courier_message(courier_move.MessageState.WAITING, "Two."))
            return self.stop_mailbox(mailbox)

        with patch.object(courier_move, "stop_mailbox", side_effect=change_session):
            code, output = self.transfer("rollback", "courier", "--take-mail")
        self.assertEqual((code, self.fields()["mailbox"], self.saved_mail(self.member.id)), (2, "cargo-courier", []), output)
        self.assertIn("the session changed during the stop. Run the command again", output)
        _ = self.take_mail()
        self.assertEqual(sorted(self.saved_mail(self.member.id)), ["One.", "Two."])

    def test_a_rollback_without_the_option_can_take_the_mail_later(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        self.save_in_courier(staff.courier_mailboxes(self.member)[0], self.courier_message(courier_move.MessageState.WAITING, BODY))
        code, output = self.transfer("rollback")
        self.assertEqual((code, self.saved_mail(self.member.id)), (0, []), output)
        self.assertIn("mailbox_transfer.py rollback courier --take-mail", output)
        _ = self.take_mail()
        self.assertEqual(self.saved_mail(self.member.id), [BODY])

    def test_a_rollback_completes_a_stop_that_did_not_end(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        self.save_in_courier(staff.courier_mailboxes(self.member)[0], self.courier_message(courier_move.MessageState.WAITING, BODY))
        with patch.object(courier_move, "stop_mailbox", side_effect=OSError("the program stopped")):
            self.assertEqual(self.transfer("rollback", "courier", "--take-mail")[0], 2)
        code, output = self.transfer("rollback")
        self.assertEqual((code, self.saved_mail(self.member.id)), (0, [BODY]), output)

    def test_mail_after_a_start_that_did_not_end_is_taken_too(self) -> None:
        mailbox = staff.courier_mailboxes(self.member)[0]
        waiting = courier_move.MessageState.WAITING
        stopped = OSError("the program stopped")
        self.assertEqual(self.transfer("start")[0], 0)
        self.save_in_courier(mailbox)
        with patch.object(staff, "set_mailbox_owner", side_effect=stopped):
            self.assertEqual(self.transfer("rollback", "courier", "--take-mail")[0], 2)

        def start_and_stop(name: str) -> None:
            # The mailbox takes mail from now on, and the program does no later step.
            self.save_in_courier(name, self.courier_message(waiting, "Two."))
            raise stopped

        with patch.object(courier_move, "start_mailbox", side_effect=start_and_stop):
            self.assertEqual(self.transfer("start")[0], 2)
        self.assertEqual(self.transfer("rollback")[0], 0)
        _ = self.take_mail()
        self.assertEqual(self.saved_mail(self.member.id), ["Two."])

    def test_a_second_run_takes_the_mail_of_the_former_conversation(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        former = staff.courier_mailboxes(self.member)[1]
        self.save_in_courier(former, self.courier_message(courier_move.MessageState.WAITING, BODY))
        with patch.object(courier_move, "stop_mailbox", side_effect=courier_move.CourierMoveFailed("a delivery did not end")):
            self.assertEqual(self.transfer("rollback", "courier", "--take-mail")[0], 2)
        self.member = self.change(self.member.id, lambda row: replace(row, current_session=staff.StaffId(LATER_SESSION)))
        code, output = self.transfer("start")
        self.assertEqual(code, 2, output)
        self.assertIn("mailbox_transfer.py rollback courier --take-mail", output)
        _ = self.take_mail()
        self.assertEqual(self.saved_mail(self.member.id), [BODY])
        self.assertIs(courier_index.read_stop(staff.record_path(), former), courier_index.MailboxStop.TAKEN)

    def test_a_former_conversation_without_a_mailbox_needs_no_stop(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        first_session = self.member.current_session
        former = staff.courier_mailboxes(self.member)[1]
        with patch.object(courier_move, "stop_mailbox", side_effect=OSError("the program is absent")):
            self.assertEqual(self.transfer("rollback", "courier", "--take-mail")[0], 2)
        self.member = self.change(self.member.id, lambda row: replace(row, current_session=staff.StaffId(LATER_SESSION)))

        def refuse_the_former(mailbox: str) -> list[courier_move.CourierMessage]:
            # The staff record does not have this conversation now.
            if mailbox == former:
                raise courier_move.CourierMoveFailed(f"cargo-courier did not stop {former} (exit 2): REFUSED")
            return self.stop_mailbox(mailbox)

        with patch.object(courier_move, "stop_mailbox", side_effect=refuse_the_former):
            _ = self.take_mail()
        self.assertEqual(self.transfer("start")[0], 0)
        # The member returns to that conversation, and its mailbox now has mail.
        self.member = self.change(self.member.id, lambda row: replace(row, current_session=first_session))
        self.save_in_courier(former, self.courier_message(courier_move.MessageState.WAITING, "One."))
        _ = self.take_mail()
        self.assertEqual(self.saved_mail(self.member.id), ["One."])

    def test_a_rollback_leaves_only_the_mail_that_cargo_courier_cannot_give_back(self) -> None:
        self.assertEqual(self.transfer("start")[0], 0)
        first, last = staff.courier_mailboxes(self.member)
        waiting = courier_move.MessageState.WAITING
        self.save_in_courier(first, self.courier_message(waiting, "One."))
        self.save_in_courier(last, self.courier_message(waiting, "Two."))

        def refuse_the_first(mailbox: str) -> list[courier_move.CourierMessage]:
            if mailbox == first:
                raise courier_move.CourierMoveFailed(f"cargo-courier did not stop {first} (exit 3): damaged")
            return self.stop_mailbox(mailbox)

        with patch.object(courier_move, "stop_mailbox", side_effect=refuse_the_first):
            code, output = self.transfer("rollback", "courier", "--take-mail")
            self.assertEqual((code, self.fields()["mailbox"], self.saved_mail(self.member.id)), (2, "cargo-courier", []), output)
            self.assertIn("`mailbox_transfer.py rollback courier` gives the mailbox to send.py without this mail", output)
            code, output = self.transfer("rollback")
            self.assertEqual((code, self.saved_mail(self.member.id)), (0, ["Two."]), output)
            self.assertNotIn("mailbox", self.fields())
            self.assertIn(f"Mail can stay in cargo-courier, and no program delivers it: {first}: ", output)
            # The field is gone, so this error does not name the way without the mail.
            code, output = self.transfer("rollback", "courier", "--take-mail")
            self.assertEqual(code, 2, output)
            self.assertNotIn("without this mail", output)
        self.assertEqual(self.transfer("start")[0], 2)
        _ = self.take_mail()
        self.assertEqual(sorted(self.saved_mail(self.member.id)), ["One.", "Two."])

    def test_the_reader_gets_the_notice_of_a_retired_or_transferred_sender(self) -> None:
        writer = fixture_member("producer", name="writer", runtime_id=UNIT_SESSION)
        reader = staff.local_snapshot().by_current_session(READER_SESSION)
        assert reader is not None
        for field, value in (("mailbox", "cargo-courier"), (staff.LEGACY_PRODUCER_MARK, True)):
            with self.subTest(field=field):
                self.assertEqual(self.transfer("start")[0], 0)
                _ = self.change(writer.id, lambda row: replace(row, unknown_fields={**writer.unknown_fields, field: value}))
                message = self.courier_message(courier_move.MessageState.UNCERTAIN, sender=writer.id)
                self.save_in_courier(staff.courier_mailboxes(self.member)[0], message)
                with patch.object(send, "keep_courier_mail", side_effect=OSError("stop")):
                    self.assertEqual(self.transfer("rollback", "courier", "--take-mail")[0], 2)
                _ = self.take_mail()
                notice, = self.saved_mail(reader.id)
                self.assertIn("Ask the recipient if it arrived.", notice)
                self.assertIn("Writer", notice)
                self.assertIn(str(uuid.UUID(message.id)), notice)
                self.assertEqual(self.saved_mail(writer.id), [])
                self.assertEqual(self.saved_mail(send.outbox_identity(writer.id)), [])
                send.queue_path(send.staff_queue_key(reader.id)).unlink()

    def test_a_stop_before_the_write_leaves_the_old_mailbox(self) -> None:
        before = self.staff_state()
        with patch.object(staff, "set_mailbox_owner", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            _ = self.transfer("start")
        self.assertEqual(self.staff_state(), before)
        self.keep()
        self.assert_refused("queued: 1", "send.py delivers this mail first")

    def wakes(self) -> list[list[str]]:
        return [["wake", "--mailbox", name] for name in sorted(staff.courier_mailboxes(self.member))]

    @contextmanager
    def real_record(self) -> Generator[list[list[str]]]:
        """Use a record that starts the index build and the wake, and collect the started commands."""
        document = self.staff_file.read_text()
        _ = os.environ.pop("STAFF_FILE")
        record = staff.record_path()
        self.assertTrue(record.is_relative_to(self.root), record)
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = record.write_text(document)
        _ = record.with_name(courier_index.BOOT_STATE).write_text("boot-1")
        starts: list[list[str]] = []

        def start(command: list[str], **_options: object) -> None:
            starts.append(command[7:])

        with (patch.object(staff, "_copy_to_mac"), patch.object(courier_index, "refresh"),
              patch.object(boot_identity, "boot_identity", return_value="boot-1"),
              patch.object(subprocess, "Popen", start)):
            yield starts

    def test_the_staff_writer_starts_one_wake_for_each_mailbox(self) -> None:
        with self.real_record() as starts:
            code, output = self.transfer("start", self.member.id)
            self.assertEqual(code, 0, output)
        self.assertEqual(starts, self.wakes())

    def test_a_second_command_completes_the_index_and_the_wake(self) -> None:
        with self.real_record() as starts:
            for command in ("start", "rollback"):
                with self.subTest(command=command), patch.object(courier_index, "refresh", side_effect=KeyboardInterrupt) as stop:
                    with self.assertRaises(KeyboardInterrupt):
                        _ = self.transfer(command, self.member.id)
                    stop.side_effect = None
                    stop.reset_mock()
                    code, output = self.transfer(command, self.member.id)
                    self.assertEqual(code, 0, output)
                    self.assertIn("already owns the mailbox", output)
                    stop.assert_called_once()
        self.assertEqual(starts, self.wakes())
