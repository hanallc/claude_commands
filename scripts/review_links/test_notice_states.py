"""Check List delivery through the sender and the page."""
from __future__ import annotations

import io
import json
import os
import subprocess
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlencode
from uuid import uuid4

from scripts.lib import conf
from scripts.message import review_hold, send, send_result, session_send, test_send_batches
from scripts.message.send_test_support import write_send_config
from scripts.production import list_records, staff, the_list, unrouted_alert
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.review_links import change_page, list_page, new_item_dialog, notice_alerts, serve
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, setUpModule as setUpModule


LONG_WORDS_SENDER = """import json
import os
import sys

sys.path.insert(0, {source!r})
_ = os.environ.pop("TEST_SENDER_GUARD", None)
from scripts.message import send


def accept(options):
    words = send.body_text(options)
    with open({sent!r}, "a") as stream:
        print(json.dumps(dict(to=options.to, size=len(words), end=words.rstrip()[-20:])), file=stream)
    return send.Result("sent", "The fixture has the words.")


send.send = accept
raise SystemExit(send.main(sys.argv[1:]))
"""


class NoticeStates(ReviewLinksServerFixture):
    def test_notice_states(self) -> None:
        """A and A3 have no queue or current receipt. The stop limit precedes the deadline.
        C and D have no drain or transport failure before release or resume.
        E has no open notice, send, drain, failure, stop, deadline or retry button.
        """
        self.places(("A",))

    def test_reserved_copy_stops(self) -> None:
        self.places(("reserved-4",))

    def test_early_receipt_after_reservation(self) -> None:
        self.places(("reserved-1", "reserved-2"))

    def test_stop_after_queue_loss(self) -> None:
        self.places(("lost-stop", "lost-reserved"))

    def test_queue_deadline(self) -> None:
        self.places(("B",))

    def test_queue_copy_limit(self) -> None:
        self.places(("B3",))

    def test_missing_queue_row(self) -> None:
        self.places(("lost",))

    def test_producer_deadline(self) -> None:
        self.places(("C",))

    def test_pause_and_resume(self) -> None:
        self.places(("D",))

    def test_retry_and_stop(self) -> None:
        self.places(("B-stop", "C-stop", "D-stop", "B3-stop"))

    def test_retry_after_stops(self) -> None:
        self.places(("A-one", "A-three"))

    def test_interruption_with_three_queued_copies(self) -> None:
        self.places(("B3-queued-stop", "B3-queued-fail"))

    def test_failure_and_new_session(self) -> None:
        self.places(("B-fail", "B3-fail", "B3-session"))

    def test_release_timer_reads_a_late_receipt(self) -> None:
        fixture = test_send_batches.SendTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _ = write_send_config(fixture.root / "config/send.conf", "director_batch_retry_seconds=1")
        state_home = fixture.root / "state"
        state = state_home / "message"
        address = staff.StaffId("session:" + uuid4().hex)
        proof = uuid4().hex
        with patch.object(send, "STATE", state), patch.object(review_hold, "message_state_directory", return_value=state):
            message = send.Message(address, "fixture", "", "Check the timer.", "review:timer",
                                   review_delivery=True, review_queue_recipient="owner")
            send.enqueue(message, "busy", send.now(), recipient=send.StableRecipient(address), kept_after_busy=True)
            path = send.queue_for(address)
            entry, = send.read_queue(path)
            session = address.removeprefix("session:")
            _ = send.record_copy([send.kept_attempt_key(entry)], address, proof=send.RelayTranscriptReceipt(
                session=session, text=message.text, delivery_id=proof))
            self.receipt(proof, session)
            self.assertTrue(review_hold.arm_kept_timer(address, send.now().timestamp()))
            command = cast(list[str], json.loads((fixture.root / "producer-timers").read_text().splitlines()[-1]))
            start = next(i for i, arg in enumerate(command[1:], 1) if not arg.startswith("--"))
            self.assertEqual(command[start:], review_hold.timer_gate([*review_hold.kept_command(address), "timer"]))
            env = dict(os.environ, XDG_STATE_HOME=str(state_home), XDG_RUNTIME_DIR=str(fixture.root), DBUS_SESSION_BUS_ADDRESS="unix:path=/dev/null",
                       STAFF_FILE=str(fixture.root / "staff.json"))
            _ = Path(env["STAFF_FILE"]).write_text('{"schema":2,"rows":[]}')
            result = subprocess.run(command[start:], env=env, capture_output=True, text=True, timeout=25)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(send.read_queue(path), result.stderr)
            self.assertIn('"sent"', (state / "log.jsonl").read_text())

    @staticmethod
    def receipt(proof: str, session: str) -> None:
        path = send.STATE / "postmaster/results" / (proof + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"id": proof, "outcome": "delivered", "sha256": "a" * 64,
            "detail": "Delivered.", "claimed_ms": 1, "finished_ms": 2, "session_id": session}))

    def worker_go(self) -> tuple[test_send_batches.SendTests, staff.StaffRow, str, str]:
        """Save one Go for a worker. The result has the key and the Go id."""
        worker = staff.StaffRow(staff.StaffId(str(uuid4())), "worker", "impl", staff.ReportsTo(staff.StaffId("parent")),
                                current_session=staff.StaffId(str(uuid4())))
        keeper, _, item, _, body = self.go_fixture(target=worker)
        config = {key: os.environ[key] for key in ("CONF_DIR", "REVIEW_LINKS_ROOT", "CHANGE_REVIEW_DIR", "SHOWRUNNER_STATE_DIR")}
        go_id, _ = list_page.save_go(self.root, self.root, body, "192.0.2.2")
        fixture = test_send_batches.SendTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, config)))
        fixture.staff_rows[worker.id] = worker
        fixture.staff_member("parent", "parent")
        fixture.staff_rows[keeper.id] = keeper
        _ = write_send_config(conf.path("send"), "session_batch_minutes=15\ndelivery_copy_limit=3")
        source = list_records.folder(keeper.id) / f"{item.id}.md"
        return fixture, worker, change_page.review_delivery_key(source, item.id, go_id), go_id

    @staticmethod
    def go_bridge(key: str, person: str) -> Mock:
        def bridge(command: list[str], *, input: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if key not in command or person not in command:
                return subprocess.CompletedProcess(command, 0, "SENT: ok", "")
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                code = send.main([*command[2:], "--text", input])
            return subprocess.CompletedProcess(command, code, output.getvalue(), errors.getvalue())

        return Mock(run=Mock(side_effect=bridge), TimeoutExpired=subprocess.TimeoutExpired)

    def test_worker_copy_count_continues_in_the_next_queue_row(self) -> None:
        _, worker, key, go_id = self.worker_go()
        with (patch.object(review_hold, "request_kept_delivery"), patch.object(review_hold, "start_kept_delivery"),
              patch.object(session_send, "subprocess", self.go_bridge(key, worker.id)),
              patch.object(send, "resolve_recipient", return_value=send.PaneWorkerRecipient(worker)),
              patch.object(send, "deliver_worker_text", return_value=send.WorkerMessageUnconfirmed("pending", "No receipt.")) as copies,
              patch.object(send, "send_director_handoff", return_value=send.DirectorHandoff.ACCEPTED) as parent,
              patch.object(send, "now", return_value=send.now()) as clock):
            for count in (1, 2, 3):
                _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                self.assertEqual((copies.call_count, send.review_copies(key, worker.id)), (count, count))
                clock.return_value = send.now() + timedelta(minutes=16)
                self.assertEqual(send.deliver_kept(worker.id), 0)
                self.assertEqual(send.read_queue(send.queue_path(send.staff_queue_key(worker.id))), [])
            for _ in range(2):
                clock.return_value = send.now() + timedelta(minutes=16)
                _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                self.assertEqual(copies.call_count, 3)
                self.assertIsInstance(list_page.go_words_status(self.root, go_id), change_page.FailedDelivery)
            # The sender accepts each alert key one time.
            self.assertEqual(len({cast(tuple[object, ...], call.args)[-1] for call in parent.call_args_list}), 1)
            with unrouted_alert.list_timer_sends(), change_page.retry_saved_words():
                _ = list_page.deliver_go(self.root, go_id, retry_words=True)
            self.assertEqual((copies.call_count, send.review_copies(key, worker.id)), (4, 1))

    def test_a_new_worker_session_starts_the_copy_count_again(self) -> None:
        fixture, worker, key, go_id = self.worker_go()
        with (patch.object(review_hold, "request_kept_delivery"), patch.object(review_hold, "start_kept_delivery"),
              patch.object(session_send, "subprocess", self.go_bridge(key, worker.id)),
              patch.object(send, "resolve_recipient") as route,
              patch.object(send, "deliver_worker_text", return_value=send.WorkerMessageUnconfirmed("pending", "No receipt.")) as copies,
              patch.object(send, "send_director_handoff", side_effect=self.accept_alert()) as parent,
              patch.object(send, "now", return_value=send.now()) as clock):
            first, second = str(worker.current_session), str(uuid4())
            # The unknown session and a session that already got the words start no new group.
            for session, total in ((first, 3), ("", 3), (second, 6), (first, 6), (second, 6)):
                with self.subTest(session=session, total=total):
                    row = replace(worker, current_session=staff.StaffId(session))
                    fixture.staff_rows[worker.id] = row
                    route.return_value = send.PaneWorkerRecipient(row)
                    for _ in range(4):
                        _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                        clock.return_value = send.now() + timedelta(minutes=16)
                        _ = send.deliver_kept(worker.id)
                    self.assertEqual(copies.call_count, total)
                    self.assertEqual(parent.call_count, total // 3)

    def test_each_worker_session_gets_at_most_three_copies(self) -> None:
        fixture, worker, key, go_id = self.worker_go()
        with (patch.object(review_hold, "request_kept_delivery"), patch.object(review_hold, "start_kept_delivery"),
              patch.object(session_send, "subprocess", self.go_bridge(key, worker.id)),
              patch.object(send, "resolve_recipient") as route,
              patch.object(send, "deliver_worker_text", return_value=send.WorkerMessageUnconfirmed("pending", "No receipt.")) as copies,
              patch.object(send, "send_director_handoff", side_effect=self.accept_alert()) as parent):
            first, second, third = str(worker.current_session), str(uuid4()), str(uuid4())
            # The worker changes its session while the queue still has the notice.
            for session, checks, total, alerts in ((first, 1, 2, 0), (second, 4, 5, 1), (first, 2, 5, 1), (third, 1, 7, 1),
                                                   (second, 2, 7, 2), (first, 1, 7, 2)):
                with self.subTest(session=session, total=total):
                    row = replace(worker, current_session=staff.StaffId(session))
                    fixture.staff_rows[worker.id] = row
                    route.return_value = send.PaneWorkerRecipient(row)
                    for _ in range(checks):
                        _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                        _ = send.deliver_kept(worker.id)
                    self.assertEqual((copies.call_count, parent.call_count), (total, alerts))
            with change_page.retry_saved_words():
                _ = list_page.deliver_go(self.root, go_id, retry_words=True)
            self.assertEqual((copies.call_count, send.review_copies(key, worker.id)), (8, 1))
            # The session changes during a queue send. The copy counts for the session that got it.
            row = replace(worker, current_session=staff.StaffId(str(uuid4())))
            route.return_value = send.PaneWorkerRecipient(row)
            _ = send.deliver_kept(worker.id)
            fixture.staff_rows[worker.id] = row
            for _ in range(4):
                _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                _ = send.deliver_kept(worker.id)
            self.assertEqual(copies.call_count, 11)

    def test_an_unreadable_key_file_keeps_its_data_and_the_send_result(self) -> None:
        _, worker, key, _ = self.worker_go()
        path = send.STATE / "keys.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("{damaged")
        with redirect_stderr(io.StringIO()) as errors:
            send.record_worker_session(key, worker.id, str(worker.current_session))
        self.assertEqual(path.read_text(), "{damaged")
        self.assertIn("the copy count is not saved", errors.getvalue())

    @staticmethod
    def accept_alert(failures: int = 0) -> Callable[[str, str, send.QueuedMessage, str], send.DirectorHandoff]:
        """Record each accepted alert, as the sender does. The first alerts can fail."""
        left = [send.DirectorHandoff.RETRY] * failures

        def accept(_address: str, _heading: str, _entry: send.QueuedMessage, receipt: str) -> send.DirectorHandoff:
            if left:
                return left.pop()
            send.record_once("kept-handoff:" + receipt)
            return send.DirectorHandoff.ACCEPTED

        return accept

    def test_retry_words_permits_one_alert_after_an_alert_of_the_sender(self) -> None:
        _, worker, key, go_id = self.worker_go()
        record = notice_alerts.group_path(key, worker.id)
        with (patch.object(review_hold, "request_kept_delivery"), patch.object(review_hold, "start_kept_delivery"),
              patch.object(session_send, "subprocess", self.go_bridge(key, worker.id)),
              patch.object(send, "resolve_recipient", return_value=send.PaneWorkerRecipient(worker)),
              patch.object(send, "deliver_worker_text", return_value=send.WorkerMessageUnconfirmed("pending", "No receipt.")),
              patch.object(send, "send_director_handoff", side_effect=self.accept_alert()) as parent,
              patch.object(send, "now", return_value=send.now()) as clock):

            def group() -> None:
                for _ in range(4):
                    _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                    clock.return_value = send.now() + timedelta(minutes=16)
                    _ = send.deliver_kept(worker.id)

            group()
            self.assertEqual(parent.call_count, 1)
            for damaged in (False, True):
                with self.subTest(damaged=damaged):
                    if damaged:
                        _ = record.write_text("{")
                    parent.reset_mock()
                    with change_page.retry_saved_words():
                        _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                    clock.return_value = send.now() + timedelta(minutes=16)
                    _ = send.deliver_kept(worker.id)
                    self.assertEqual(parent.call_count, 1)
                    # The deadline came before the copy limit, so this press keeps the notice id.
                    with change_page.retry_saved_words():
                        _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                    group()
                    self.assertEqual(parent.call_count, 2)

    def test_the_deadline_sends_the_holder_alert_that_failed(self) -> None:
        _, worker, key, go_id = self.worker_go()
        with (patch.object(review_hold, "request_kept_delivery"), patch.object(review_hold, "start_kept_delivery"),
              patch.object(session_send, "subprocess", self.go_bridge(key, worker.id)),
              patch.object(send, "resolve_recipient", return_value=send.PaneWorkerRecipient(worker)),
              patch.object(send, "deliver_worker_text", return_value=send.Result("retry", "The pane is closed.")),
              patch.object(send, "keep_for_reader", return_value=send.Result("failed", "No reader.")),
              patch.object(send, "send_director_handoff", side_effect=self.accept_alert(1)) as parent,
              patch.object(send, "now", return_value=send.now()) as clock):
            for alerts in (1, 2, 2):
                _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                self.assertEqual(parent.call_count, alerts)
                clock.return_value = send.now() + timedelta(minutes=16)
                _ = send.deliver_kept(worker.id)
                self.assertEqual(parent.call_count, 2)

    def test_a_worker_with_no_open_pane_keeps_the_words_and_its_holder_gets_one_alert(self) -> None:
        fixture, worker, key, go_id = self.worker_go()
        mailbox = send.queue_path(send.staff_queue_key(worker.id))
        with (patch.object(review_hold, "request_kept_delivery"), patch.object(review_hold, "start_kept_delivery"),
              patch.object(session_send, "subprocess", self.go_bridge(key, worker.id)),
              patch.object(send, "resolve_recipient", return_value=send.PaneWorkerRecipient(worker)),
              patch.object(send, "deliver_worker_text", return_value=send.Result("retry", "The pane is closed.")),
              patch.object(send, "send_director_handoff", return_value=send.DirectorHandoff.ACCEPTED) as parent,
              patch.object(send, "now", return_value=send.now()) as clock):
            notices: set[str | None] = set()
            for minute in range(1, 16):
                _ = list_page.deliver_go(self.root, go_id, retry_words=True)
                row, = send.read_queue(mailbox)
                notices.add(row.get("review_notice"))
                self.assertEqual((row["key"], row["reason"]), (key, send.WORKER_UNCONFIRMED))
                self.assertEqual(send.review_copies(key, worker.id), 0)
                parent.assert_called_once()
                self.assertNotIsInstance(list_page.go_words_status(self.root, go_id), change_page.DeliveryConfirmed)
                clock.return_value = send.now() + timedelta(minutes=1)
                if minute < 15:
                    self.assertEqual(send.deliver_kept(worker.id), send.EXIT["failed"])
            self.assertEqual((send.deliver_kept(worker.id), send.read_queue(mailbox)), (0, []))
            _ = list_page.deliver_go(self.root, go_id, retry_words=True)
            self.assertIsInstance(list_page.go_words_status(self.root, go_id), change_page.FailedDelivery)
            again, = send.read_queue(mailbox)
            self.assertEqual(notices, {again.get("review_notice")})
            # The sender accepts each alert key one time.
            self.assertEqual(len({cast(tuple[object, ...], call.args)[-1] for call in parent.call_args_list}), 1)
        logs = [cast(dict[str, str], json.loads(line)) for line in (fixture.root / "log.jsonl").read_text().splitlines()]
        self.assertEqual({row["outcome"] for row in logs if row["key"] == key} - {"skipped", "retry"}, {"kept"})

    def test_long_words_start_the_real_sender_command(self) -> None:
        """One command argument cannot hold 128 KiB. The real sender command reads the words; nothing is delivered."""
        from scripts.alerts import switch
        from scripts.build_queue import kill_action

        keeper, owner, item, _, body = self.go_fixture()
        _ = write_send_config(conf.path("send"), "")
        sent = self.root / "sent.jsonl"
        sender = self.root / "sender.py"
        _ = sender.write_text(LONG_WORDS_SENDER.format(source=str(Path(send.__file__).resolve().parents[2]), sent=str(sent)))
        limit = new_item_dialog.read_new_item_limits().body_read_bytes
        with patch.object(session_send, "SEND_SCRIPT", sender), patch.object(switch, "allowed", return_value=True):
            tell = uuid4().hex
            _ = the_list.save_feedback(keeper.id, item.id, list_records.PageFeedback(
                tell, "w" * 200_000 + "tell", recipient=owner.id, typed_words=True))
            list_page.deliver(list_page.ListFeedbackDelivery(keeper.id, item.id, tell))
            go = dict(parse_qsl(body), words="w" * 200_000 + "go")
            go_id, _ = list_page.save_go(self.root, self.root, urlencode(go), "192.0.2.2")
            _ = list_page.deliver_go(self.root, go_id)
            action = Mock(spec=kill_action.SavedKillAction, id=uuid4().hex, recipient=owner.id, message="w" * 200_000 + "kill")
            self.assertIs(kill_action.deliver(action), kill_action.DeliveryState.SENT)
            _ = the_list._send_assignment_notice(owner, "w" * 200_000 + "assignment")  # pyright: ignore[reportPrivateUsage]
            outcome, error = unrouted_alert.message_outcome(f"staff:{owner.id}", "nate", "w" * limit + "limit")
        assert isinstance(outcome, send_result.ConfirmedSendOutcome), error
        self.assertEqual(outcome.header.outcome, "sent")
        rows = [cast(dict[str, object], json.loads(line)) for line in sent.read_text().splitlines()]
        ends = [end for end in ("tell", "go", "kill", "assignment", "limit")
                if any(cast(int, row["size"]) >= 200_000 and str(row["end"]).endswith(end) for row in rows)]
        self.assertEqual(ends, ["tell", "go", "kill", "assignment", "limit"], rows)

    def test_worker_deadlines(self) -> None:
        from scripts.alerts import switch
        from scripts.build_queue import kill_action

        _, worker, go_key, go_id = self.worker_go()
        address = send.staff_queue_key(worker.id)
        kill_id = uuid4().hex
        action = Mock(spec=kill_action.SavedKillAction, id=kill_id, recipient=worker.id, message="Build stopped.")
        for kind, key, person in (("Kill", "builds-kill:" + kill_id, address), ("Go", go_key, worker.id)):
            with (self.subTest(kind=kind), patch.object(review_hold, "request_kept_delivery"),
                  patch.object(review_hold, "start_kept_delivery"),
                  patch.object(send, "resolve_recipient", return_value=send.PaneWorkerRecipient(worker)),
                  patch.object(send, "deliver_worker_text", return_value=send.WorkerMessageUnconfirmed("pending", "No receipt.")),
                  patch.object(send, "send_director_handoff", return_value=send.DirectorHandoff.ACCEPTED) as parent,
                  patch.object(send, "now", return_value=send.now()) as clock):
                wire = self.go_bridge(key, person)
                if kind == "Kill":
                    with patch.object(switch, "allowed", return_value=True), patch.object(session_send, "subprocess", wire):
                        _ = kill_action.deliver(action)
                else:
                    with patch.object(session_send, "subprocess", wire):
                        _ = list_page.deliver_go(self.root, go_id)
                entry, = send.read_queue(send.queue_path(address))
                self.assertEqual(entry["reason"], send.WORKER_UNCONFIRMED)
                self.assertEqual(entry["key"], key)
                self.assertEqual(send.review_copies(key, person), 1)
                proof = uuid4().hex
                with send.key_states() as states:
                    states[send.kept_attempt_key(entry)]["kept_receipts"] = [send.RelayTranscriptReceipt(
                        session=worker.current_session, text=entry["text"], delivery_id=proof)]
                for minute in range(32):
                    if minute:
                        clock.return_value = send.now() + timedelta(minutes=1)
                    if minute >= 15:
                        self.assertEqual(send.deliver_kept(worker.id), 0)
                    self.assertEqual(parent.call_count, int(minute >= 15))
                self.assertIn(person, send.read_key_states()[key].get("missed_reviews", {}))
                self.receipt(proof, worker.current_session)
                self.assertEqual(send.retry_missed_review(key, person, address, worker.current_session, retry_words=False), "")
                self.assertNotIn(person, send.read_key_states()[key].get("missed_reviews", {}))

    def places(self, places: tuple[str, ...]) -> None:
        morty, _ = self.list_keeper_item("List owner")
        config = {key: os.environ[key] for key in ("CONF_DIR", "REVIEW_LINKS_ROOT", "CHANGE_REVIEW_DIR")}
        fixture = test_send_batches.SendTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, config)))
        _ = write_send_config(conf.path("send"), "delivery_copy_limit=3\nproducer_batch_minutes=15\nsession_batch_minutes=15")
        _ = self.enterContext(patch.object(review_hold, "request_kept_delivery", return_value=True))
        _ = self.enterContext(patch.object(review_hold, "start_kept_delivery"))
        reader = duty_holder_fixture(staff.Duty.MESSAGE_OWNER_NOTICES)
        fixture.staff_rows.clear()
        fixture.staff_rows["id-1"] = reader
        fixture.staff_rows[morty.id] = morty
        parent = replace(morty, id=staff.StaffId(str(uuid4())), kind="showrunner", name="parent",
                         current_session=staff.StaffId("parent"))
        fixture.session(parent.current_session, parent.name)
        fixture.staff_rows["parent"] = parent
        for place in places:
            kind = place.partition("-")[0]
            with (self.subTest(place=place), patch.dict(os.environ, SHOWRUNNER_STATE_DIR=str(fixture.root / place))):
                owner = replace(morty, id=staff.StaffId(str(uuid4())), name="owner" + place,
                                current_session=staff.StaffId("recipient" if kind == "D" else "session-" + place))
                if kind not in ("C", "B3"):
                    owner = replace(owner, kind="unit", unit_type=staff.UnitDetails("direct"), parent=staff.ReportsTo(parent.id))
                if kind == "B3":
                    owner = replace(owner, kind="showrunner")
                if kind == "D":
                    fixture.session(owner.current_session, owner.name)
                    owner = replace(owner, paused=staff.Paused("2026-11-29T21:59:00-05:00", "operator", "maintenance"))
                fixture.staff_rows[owner.current_session] = owner
                fixture.relayed.clear()
                fixture.outcome = send.Result("sent", "ok")
                self.walk(fixture, place, morty, owner, reader)

    def walk(self, fixture: test_send_batches.SendTests, place: str, keeper: staff.StaffRow, owner: staff.StaffRow,
             reader: staff.StaffRow) -> None:
        item = the_list.add(keeper.id, "Check the notice", owner=owner.id, source="nate", changes={})
        request = uuid4().hex
        words = "Check the total and include every word after the first ten. Final word " + place
        _ = the_list.save_feedback(keeper.id, item.id, list_records.PageFeedback(request, words, recipient=owner.id))
        at = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        group = review_hold.BatchRecipientKey(owner.id)
        source = list_records.folder(keeper.id) / f"{item.id}.md"
        key = change_page.review_delivery_key(source, item.id, request)
        address = "session:" + owner.current_session
        responses: list[str] = []
        stop = place.startswith("A")

        refuse = place == "B"
        kind, _, action = place.partition("-")
        submission = list_page.ListFeedbackDelivery(keeper.id, item.id, request)

        def retry() -> None:
            with unrouted_alert.list_timer_sends(), change_page.retry_saved_words():
                _ = list_page.deliver_with_outcome(submission, retry_words=True)

        def interrupt() -> None:
            nonlocal stop, refuse
            stop = action.endswith("stop")
            refuse = action.endswith("fail")
            with unrouted_alert.list_timer_sends(), patch.object(send, "read_key_states", wraps=send.read_key_states) as reads:
                list_page.deliver(submission)
                if stop:
                    self.assertEqual(reads.call_count, 1)
            stop = refuse = False
            saved = the_list.feedback_requests(list_records.load(keeper.id, item.id))[request]
            missing = kind == "D" or place == "B3-stop" or action.endswith("fail")
            self.assertEqual(saved.failed_recipients, (owner.id,) if missing else ())

        def bridge(command: list[str], *, input: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if stop and key in command:
                raise subprocess.TimeoutExpired(command, 55)
            if refuse and key in command:
                command = [*command, "--unknown-option"]
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                try:
                    code = send.main([*command[2:], "--text", input])
                except SystemExit as error:
                    self.assertEqual(error.code, 2)
                    code = 2
            responses.append(output.getvalue() + errors.getvalue())
            return subprocess.CompletedProcess(command, code, output.getvalue(), errors.getvalue())

        def check(missing: bool, copies: int, alerts: int) -> None:
            self.assertEqual(f"Not sent to {owner.name}." in list_page.render(self.root).decode(), missing, responses)
            self.assertEqual(send.review_copies(key, owner.id), copies)
            self.assertEqual(len(fixture.relayed), alerts, responses)

        with (patch.object(session_send, "subprocess", Mock(run=bridge, TimeoutExpired=subprocess.TimeoutExpired)),
              patch.object(send, "now", return_value=at) as clock,
              patch.object(review_hold, "time", side_effect=lambda: send.now().timestamp())):
            if kind == "reserved" or kind == "lost" and action:
                proof = uuid4().hex
                if kind == "lost":
                    self.server.resend_list_words()
                    path = send.queue_for(address)
                    self.assertTrue(send.read_queue(path))
                    state = send.read_key_states()[key]
                    self.assertEqual(send.accepted_wait(state, owner.id, state["last"][owner.id]), send_result.HandoffWait.QUEUED)
                    path.unlink()
                reserved = kind == "reserved" or action == "reserved"
                if reserved:
                    send.ReviewCopy(key, owner.id, address, send.RelayTranscriptReceipt(
                        session=owner.current_session, text=words, delivery_id=proof)).reserve()
                stop = True
                record = self.root / notice_alerts.FOLDER / notice_alerts.filename(key, owner.id)
                rounds = int(action) if kind == "reserved" else 4
                for count in range(1, rounds + 1):
                    clock.return_value = at + timedelta(minutes=count)
                    self.server.resend_list_words()
                    saved = the_list.feedback_requests(list_records.load(keeper.id, item.id))[request]
                    self.assertEqual(saved.failed_recipients, () if reserved and count < 3 else (owner.id,))
                    self.assertEqual(notice_alerts.read(record).stops, count)
                    self.assertEqual(len(fixture.relayed), int(count >= 3))
                if reserved:
                    stop = False
                    self.receipt(proof, owner.current_session)
                    self.server.resend_list_words()
                    self.assertFalse(record.exists())
                    saved = the_list.feedback_requests(list_records.load(keeper.id, item.id))[request]
                    self.assertEqual((saved.state, saved.failed_recipients), ("sent", ()))
                    check(False, 0, int(rounds >= 3))
                return
            if kind == "B3":
                with fixture.unconfirmed_review(owner.current_session) as (_, tick):
                    fixture.staff_rows[owner.current_session] = owner
                    self.server.resend_list_words()
                    check(False, 1, 1)
                    if action.startswith("queued-"):
                        entry, = send.read_queue(send.queue_for(address))
                        attempt = send.kept_attempt_key(entry)
                        for count in (2, 3):
                            self.assertEqual(send.record_copy([attempt], address), count)
                        interrupt()
                        self.assertEqual(send.review_copies(key, owner.id), 3)
                        self.assertTrue(send.read_queue(send.queue_for(address)))
                        return
                    for count in (2, 3):
                        tick.return_value = send.now() + timedelta(minutes=1)
                        _ = send.deliver_kept(staff.StaffId(address))
                        self.server.resend_list_words()
                        check(count == 3, count if count < 3 else 0, count)
                    self.assertTrue(send.read_key_states()[key].get("missed_reviews", {})[owner.id].get("copies_exhausted"))
                    notice, = [row for row in send.read_queue(send.queue_path(send.staff_queue_key(reader.id))) if words in row["text"]]
                    self.assertIn(words, notice["text"])
                    self.assertIn("Possibly delivered", notice["text"])
                    logs = [cast(dict[str, str], json.loads(line)) for line in (fixture.root / "log.jsonl").read_text().splitlines()]
                    self.assertEqual([r["outcome"] for r in logs if r["key"] == key and r.get("kept_event") == "handoff"], ["kept"])
                    proof = fixture.relayed[-1].delivery_id
                    if action:
                        if action == "session":
                            session = staff.StaffId("new-owner-session")
                            fixture.session(session, owner.name)
                            del fixture.staff_rows[owner.current_session]
                            fixture.staff_rows[session] = replace(owner, current_session=session)
                            self.server.resend_list_words()
                        else:
                            interrupt()
                            retry()
                        self.assertEqual(send.review_copies(key, owner.id), 1, responses)
                        self.assertEqual(len([m for m in fixture.relayed if words in m.text]), 4)
                        self.assertNotIn(owner.id, send.read_key_states()[key].get("missed_reviews", {}))
                        return
                    assert proof
                    self.receipt(proof, owner.current_session)
                    self.server.resend_list_words()
                    check(False, 0, 3)
                return
            if kind == "C":
                self.assertEqual(send.main(["--here", "--to", address, "--from", "fixture", "--text", "Earlier."]), 0)
            self.server.resend_list_words()
            check(kind in ("A", "D") or refuse, 0, int(refuse))
            if kind == "A" and action:
                if action == "three":
                    for minute in (1, 2):
                        clock.return_value = at + timedelta(minutes=minute)
                        self.server.resend_list_words()
                        check(True, 0, int(minute == 2))
                previous = int(action == "three")
                with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID=str(uuid4())):
                    retry()
                    check(True, 0, previous)
                    for minute in (3, 4):
                        clock.return_value = at + timedelta(minutes=minute)
                        self.server.resend_list_words()
                        check(True, 0, previous + int(minute == 4))
                return
            if action:
                interrupt()
                retry()
                check(kind == "D" or action == "fail", 0, int(action == "fail"))
                if kind == "C":
                    fixture.session(owner.current_session, owner.name)
                    fixture.staff_rows[owner.current_session] = owner
                    clock.return_value = at + timedelta(minutes=16)
                    result = send.release_producer_batch(group)
                    self.assertEqual(result.outcome, "sent", result.detail)
                    self.server.resend_list_words()
                    check(False, 0, 1)
                elif kind == "B":
                    with (patch.object(serve, "loaded_module_stamps", return_value={}),
                          patch.object(change_page, "recover_pending"), patch.object(list_page, "recover_pending"),
                          serve.ReviewLinksServer(("127.0.0.1", 0), self.root) as restarted):
                        restarted.resend_list_words()
                    check(action == "fail", 0, int(action == "fail"))
                return
            if refuse:
                self.assertIn("List feedback needs attention", fixture.relayed[0].text)
                refuse = False
                self.server.resend_list_words()
                check(True, 0, 1)
            if place == "lost":
                path = send.queue_for(address)
                original, = send.read_queue(path)
                path.unlink()
                clock.return_value = at + timedelta(minutes=1)
                self.server.resend_list_words()
                replacement, = send.read_queue(path)
                self.assertEqual(replacement.get("review_notice"), original.get("review_notice"))
                self.assertEqual(replacement.get("kept_notice_at"), original.get("kept_notice_at"))
                lost, = [row for line in (fixture.root / "log.jsonl").read_text().splitlines()
                         if (row := cast(dict[str, str], json.loads(line))).get("kept_event") == "lost"]
                self.assertEqual((lost["key"], lost["to"], lost["outcome"]), (key, owner.id, "kept"))
                check(False, 0, 0)
            if place == "A":
                for count in (2, 3, 4):
                    self.server.resend_list_words()
                    check(True, 0, int(count >= 3))
                stop = False
                for _ in range(2):
                    self.server.resend_list_words()
                check(True, 0, 1)
            if place in ("B", "C", "lost"):
                for minute in range(1, 32):
                    clock.return_value = at + timedelta(minutes=minute)
                    if minute != 1 or place != "lost":
                        self.server.resend_list_words()
                    _ = send.deliver_kept(staff.StaffId(address))
                    self.assertEqual(send.review_copies(key, owner.id), 0, minute)
                    if place == "C":
                        send.report_overdue_messages(group)
                        alerts = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
                        self.assertEqual(len(alerts), int(minute >= 16), minute)
                    else:
                        _ = send.check_kept_notices(send.kept_member(staff.StaffId(address)))
                        self.assertEqual(len(fixture.relayed), int(place == "B") + int(minute >= 15), minute)
            else:
                clock.return_value = at + timedelta(minutes=31)
            if place == "C":
                self.assertTrue(group.state_path.exists(), responses)
                send.report_overdue_messages(group)
                send.report_overdue_messages(group)
                notice, = send.read_queue(send.queue_path(send.staff_queue_key(reader.id)))
                self.assertIn(words, notice["text"])
                self.assertIn("Not delivered yet", notice["text"])
                self.assertIn(words, send.pending(send.staff_queue_key(reader.id)))
            elif place == "A":
                # The List alert also covers the sender.
                _ = send.check_kept_notices(send.kept_member(staff.StaffId(address)))
                self.assertEqual(len(fixture.relayed), 1)
            elif place in ("B", "lost"):
                member = send.kept_member(staff.StaffId(address))
                _ = send.check_kept_notices(member)
                _ = send.check_kept_notices(member)
                alert = fixture.relayed[-1]
                self.assertEqual(alert.to, fixture.relayed[0].to)
                self.assertIn(words, alert.text)
                self.assertIn("Not delivered yet", alert.text)
            self.server.resend_list_words()
            check(True, 0, {"A": 1, "B": 2, "lost": 1}.get(place, 0))
            logs = [cast(dict[str, str], json.loads(line)) for line in (fixture.root / "log.jsonl").read_text().splitlines()]
            self.assertIn("queued" if place in ("A", "B", "lost") else "kept", [row["outcome"] for row in logs if row["key"] == key])
            if place == "C":
                _, overdue = review_hold.overdue_messages(group, send.now().timestamp())
                saved, = [message for message in overdue if message.key == key]
                self.assertTrue(send.once_accepted("kept-handoff:" + saved.message_id))
                group.state_path.unlink()
                with send.key_states() as states:
                    states.setdefault(key, {"last": {}}).setdefault("review_notices", {})[owner.id] = saved.message_id
                message = send.Message(address, saved.sender, "", saved.text, key,
                                       review_delivery=True, review_queue_recipient=owner.id)
                send.enqueue(message, send.REPEAT_KEPT, send.now(), recipient=send.StableRecipient(address),
                             kept_after_busy=True)
                clock.return_value = send.now() + timedelta(minutes=16)
                with patch.object(send, "queued_review_arrived", side_effect=AssertionError("Repeated receipt scan")):
                    _ = send.check_kept_notices(send.kept_member(staff.StaffId(address)))
                self.assertTrue(send.review_delay(send.read_key_states(), saved.message_id))
                self.server.resend_list_words()
                check(True, 0, 0)
                return
            if place == "D":
                self.assertEqual(send.send(fixture.resume_recipient(owner)).outcome, "sent")
                self.assertIn(words, fixture.continuation_file().read_text())
                fixture.staff_rows[owner.current_session] = replace(owner, paused=staff.Active())
            elif place in ("A", "B", "lost"):
                fixture.session(owner.current_session, owner.name)
                fixture.staff_rows[owner.current_session] = owner
                self.assertEqual(send.deliver_kept(staff.StaffId(address)), 0)
                self.assertIn(words, fixture.relayed[-1].text)
            else:
                return
            with self.subTest(place="E", after=place):
                total = len(fixture.relayed)
                self.server.resend_list_words()
                check(False, 0, total)
                self.server.resend_list_words()
                check(False, 0, total)
