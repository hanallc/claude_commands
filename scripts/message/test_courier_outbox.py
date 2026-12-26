"""Test the outbox that keeps a message for a transferred member until cargo-courier has it."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
import io
import time
from typing import cast, override
from unittest import mock

from scripts.alerts import switch
from scripts.lib import machines
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import courier_alarm, review_hold, send
from scripts.message.courier_result_test_support import FAILED, HELD, RESULT_TABLE, SAVED, UNCERTAIN
from scripts.message.send_test_support import setUpModule as setUpModule
from scripts.message.test_courier_guard import BODY, MEMBER, OWNER_KEY
from scripts.message.test_courier_send import NO_RECORD, ONCE, REFUSED, SILENT, Call, CourierSendFixture
from scripts.notify import push_texts
from scripts.production import courier_index, staff

RUN = "fixture-run"
WORKER_KEY = "worker-completion:fixture:pass"
SENT = next(result for result in RESULT_TABLE if result.proved)
BOTH_DUTIES = (staff.Duty.MESSAGE_OWNER_NOTICES, staff.Duty.UNROUTED_ALERTS)
ABSENT = courier_index.CourierAbsent("no program")


class CourierOutboxTests(CourierSendFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.session("recipient", "Recipient")
        self.set_mailbox()

    def release(self, member: staff.StaffId = MEMBER, minutes: float = 0) -> str:
        """Run the release worker for one outbox, and return its error text."""
        at = send.now() + timedelta(minutes=minutes)
        with (mock.patch.object(send, "now", return_value=at), redirect_stdout(io.StringIO()),
              redirect_stderr(io.StringIO()) as errors):
            _ = send.main(["deliver-kept", send.outbox_identity(member)])
        return errors.getvalue()

    def end_tries(self, member: staff.StaffId = MEMBER) -> str:
        """Release until the present limit of failures ends the tries."""
        return "".join(self.release(member) for _ in range(send.delivery_copy_limit()))

    def save_run_result(self) -> None:
        send.queue_run_result(MEMBER, RUN, BODY)

    def save_worker_result(self) -> None:
        with redirect_stderr(io.StringIO()):
            _ = send.keep_failed_worker_notice(MEMBER, "fixture-impl", BODY, send.UnavailableSender(), WORKER_KEY)

    def move_readers(self) -> tuple[staff.StaffId, staff.StaffId]:
        """Give the two duties to two transferred members."""
        first, second = (self.add_reader(duty) for duty in BOTH_DUTIES)
        for reader in (first, second):
            self.set_mailbox(identity=reader)
        return first, second

    def sends(self) -> list[Call]:
        return [call for call in self.calls() if call.arguments[0] == "send"]

    def test_a_result_arrives_one_time_after_a_stop_at_each_saved_state(self) -> None:
        for name, save, shown in (("run", self.save_run_result, "detached-runs"),
                                  ("worker", self.save_worker_result, "fixture-impl")):
            with self.subTest(result=name):
                save()
                save()
                self.assertEqual((len(self.outbox()), self.queued(MEMBER)), (1, []))
                # The caller starts the release of the member, which starts the release of the outbox.
                with (mock.patch.object(review_hold, "start_kept_delivery") as start, redirect_stderr(io.StringIO())):
                    self.assertEqual(send.main(["deliver-kept", MEMBER]), 0)
                start.assert_called_once_with(send.outbox_identity(MEMBER))
                # The release worker stops before the program starts, and then before it saves the answer.
                for target in ("run", "_settle_courier"):
                    with mock.patch.object(send, target, side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                        _ = self.release()
                    self.assertEqual(len(self.outbox()), 1)
                with (mock.patch.object(send, "settle_queue_waits_locked", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    _ = self.release()
                _ = self.release()
                calls = self.sends()
                self.assertEqual({(call.option("--to"), call.option("--from"), call.body) for call in calls},
                                 {(OWNER_KEY, shown, BODY)})
                # cargo-courier delivers one ID one time.
                self.assertEqual((len(calls), len({call.option("--id") for call in calls})), (2, 1))
                self.assertEqual(self.outbox(), [])
                save()
                _ = self.release()
                self.assertEqual((self.outbox(), self.calls()), ([], []))

    def test_a_director_gets_the_result_of_its_worker_one_time(self) -> None:
        worker = replace(self.staff_rows["id-1"], kind="worker", parent=staff.ReportsTo(MEMBER))
        self.staff_rows[worker.id] = worker
        self.write_record()
        send.queue_run_result(worker.id, RUN, BODY)
        entry, = self.queued(worker.id)
        director = self.staff_rows[MEMBER]
        for _ in range(2):
            self.assertIs(send.send_director_handoff(director, "Heading.", entry, "fixture-receipt"), send.DirectorHandoff.ACCEPTED)
        self.assertEqual(len(self.outbox()), 1)
        _ = self.release()
        call, = self.sends()
        self.assertEqual((call.body.partition("\n")[0], call.body.count(BODY), self.outbox()), ("Heading.", 1, []))
        # The program that hands over the result stops before it saves the end of the row, and starts again.
        self.assertIs(send.send_director_handoff(director, "Heading.", entry, "fixture-receipt"), send.DirectorHandoff.ACCEPTED)
        self.assertEqual((self.outbox(), self.calls()), ([], []))

    def test_only_a_sent_notice_is_a_proof_of_delivery(self) -> None:
        reader = self.add_reader()
        self.set_mailbox(identity=reader)
        for answer, proved in ((SAVED, False), (SENT, True)):
            with self.subTest(answer=answer.text):
                self.answer(answer)
                receipt = f"fixture-{proved}"
                _ = send.keep_for_reader(OWNER_KEY, "fixture", BODY, "a fault", receipt, staff.snapshot(),
                                         context=send.OrdinaryMessage.ORDINARY)
                _ = self.release(reader)
                state = self.state(f"missing-recipient:owner:{receipt}")
                assert state is not None
                self.assertEqual((state.get("notice_delivered", False), self.outbox(reader)), (proved, []))

    def test_a_failure_gives_one_notice_when_each_reader_is_transferred(self) -> None:
        first, _ = self.move_readers()
        for answer, unknown in ((FAILED, False), (REFUSED, False), (NO_RECORD, True), (UNCERTAIN, True)):
            with self.subTest(answer=answer.text):
                self.answer(answer)
                self.save_run_result()
                _ = self.end_tries()
                self.assertEqual(self.outbox(), [])
                self.assertGreaterEqual(len(self.sends()), send.delivery_copy_limit())
                notice, = self.outbox(first)
                self.assertTrue(notice["text"].endswith(BODY))
                self.assertEqual("arrival of this message is unknown" in notice["text"], unknown)
                self.answer(SAVED)
                for reader in (first, MEMBER, first):
                    _ = self.release(reader)
                call, = self.sends()
                self.assertEqual((call.option("--to"), call.body), (send.staff_queue_key(first), notice["text"]))
                _ = (send.STATE / "keys.json").unlink()

    def test_a_notice_that_two_readers_cannot_get_ends_in_the_archive(self) -> None:
        first, second = self.move_readers()
        self.answer(FAILED)
        self.save_run_result()
        errors = ""
        for member in (MEMBER, first, second):
            self.assertEqual([entry["text"].endswith(BODY) for entry in self.outbox(member)], [True], member)
            errors += self.end_tries(member)
        self.assertEqual([self.outbox(member) for member in (MEMBER, first, second)], [[], [], []])
        archive, = (send.STATE / "undelivered-messages").iterdir()
        self.assertIn(BODY, archive.read_text())
        self.assertEqual(errors.count(f"Archived the message in {archive}"), 1)
        _ = self.calls()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            _ = send.release_waiting_batches()
        self.assertEqual(self.calls(), [])

    def test_a_held_message_stays_in_the_outbox(self) -> None:
        self.answer(HELD)
        self.save_run_result()
        _ = self.release()
        self.assertEqual(len(self.outbox()), 1)
        self.answer(SAVED)
        _ = self.release()
        self.assertEqual((len(self.sends()), self.outbox()), (2, []))

    def test_a_slow_send_does_not_stop_the_outbox_of_another_member(self) -> None:
        other = self.add_reader()
        self.set_mailbox(identity=other)
        self.save_run_result()
        send.queue_run_result(other, f"{RUN}-other", BODY)
        self.assertEqual((len(self.outbox()), len(self.outbox(other))), (1, 1))

        def answer(command: list[str], *_arguments: object, **_options: object) -> tuple[int, str, str]:
            if command[command.index("--to") + 1] == OWNER_KEY:
                # The program still handles the first member.
                _ = self.release(other)
                self.assertEqual(self.outbox(other), [])
            return SAVED.exit_code, SAVED.text, ""

        with mock.patch.object(send, "run", side_effect=answer) as run:
            _ = self.release()
        self.assertEqual((run.call_count, self.outbox()), (2, []))

    def test_a_send_with_a_recipient_kind_is_not_lost(self) -> None:
        reader = self.add_reader()
        kind = self.staff_rows[MEMBER].kind
        for answer, outcome, saved, copies in ((FAILED, "kept", 1, 0), (REFUSED, "kept", 1, 0), (SILENT, "pending", 0, 1)):
            with self.subTest(answer=answer.text):
                self.answer(answer)
                self.assertEqual(self.send_report("--recipient-kind", kind, to=MEMBER).outcome, outcome)
                self.assertEqual((len(self.outbox()), len(self.take(reader))), (saved, copies))
                self.answer(SAVED)
                _ = self.release()
                self.assertEqual(self.outbox(), [])
        with mock.patch.object(courier_index, "find_courier", side_effect=ABSENT):
            self.assertEqual(self.send_report("--recipient-kind", kind, to=MEMBER).outcome, "kept")
        self.assertEqual([entry["text"] for entry in self.outbox()], [BODY])

    def test_the_time_limit_ends_the_tries(self) -> None:
        reader = self.add_reader()
        _ = write_config_fixture(self.root / "config/send.conf", "session_batch_minutes=15\n")
        self.answer(FAILED)
        self.save_run_result()
        _ = self.release(minutes=15)
        self.assertEqual((self.outbox(), len(self.queued(reader))), ([], 1))

    def test_a_message_waits_for_an_absent_program(self) -> None:
        _ = self.move_readers()
        with mock.patch.object(courier_index, "find_courier", side_effect=ABSENT):
            self.save_run_result()
            errors = self.end_tries() + self.release()
        self.assertEqual((len(self.outbox()), errors.count("Archived the message")), (1, 1))
        _ = self.release()
        call, = self.sends()
        self.assertEqual((call.body, self.outbox()), (BODY, []))

    def test_an_absent_program_sends_the_message_to_a_reader_with_an_old_mailbox(self) -> None:
        reader = self.add_reader(staff.Duty.UNROUTED_ALERTS)
        holder = self.add_reader()
        self.set_mailbox(identity=holder)
        with mock.patch.object(courier_index, "find_courier", side_effect=ABSENT):
            self.save_run_result()
            _ = self.end_tries()
        self.assertEqual((self.outbox(), self.outbox(holder)), ([], []))
        texts = [notice["text"] for notice in self.queued(reader)]
        self.assertEqual(len([text for text in texts if BODY in text]), 1, texts)
        self.assertEqual(len([text for text in texts if "Install cargo-courier" in text]), 1, texts)

    def test_an_absent_program_gives_one_notice_each_day_for_all_members(self) -> None:
        reader = self.add_reader()
        other = self.add_reader(staff.Duty.UNROUTED_ALERTS)
        self.set_mailbox(identity=other)
        today, tomorrow = time.time(), time.time() + timedelta(days=1).total_seconds()
        with mock.patch.object(courier_index, "find_courier", side_effect=ABSENT):
            for address, clock, count in (("session:recipient", today, 1), (send.staff_queue_key(other), today, 1),
                                          ("session:recipient", tomorrow, 2)):
                with mock.patch.object(time, "time", return_value=clock):
                    self.assertEqual(self.send_report(to=address).outcome, "kept")
                self.assertEqual(len(self.queued(reader)), count)
        notices = [entry["text"] for entry in self.queued(reader)]
        for text in notices:
            self.assertEqual(text.splitlines()[-1], f"Install cargo-courier on {machines.this_machine()}.")

    def release_without_program(self, *minutes: float, sent: bool = True) -> list[str]:
        """Try the outbox at each time without cargo-courier, and return the text of each push to nate."""
        with (mock.patch.object(courier_index, "find_courier", side_effect=ABSENT),
              mock.patch.object(push_texts, "send_user_push", return_value=sent) as push):
            for at in minutes:
                _ = self.release(minutes=at)
        return [cast(push_texts.RenderedPush, call.args[0]).message for call in push.call_args_list]

    def test_nate_gets_one_push_for_one_stop_of_the_program(self) -> None:
        _ = self.move_readers()
        self.save_run_result()
        self.assertEqual(self.release_without_program(0, 9.9), [])
        text, = self.release_without_program(10.1, 14, 40, 600)
        # The other one is the daily notice for the reader, which needs the same program.
        self.assertIn("2 messages wait for it.", text)
        self.assertIn("The cause is: no program.\n", text)
        # The program starts again. The message goes out one time, and the fault ends.
        _ = self.release(minutes=601)
        _ = self.release(minutes=602)
        self.assertEqual(([call.body for call in self.sends()], self.outbox()), ([BODY], []))
        send.queue_run_result(MEMBER, f"{RUN}-second", BODY)
        self.assertEqual(self.release_without_program(620, 629), [])
        self.assertEqual(len(self.release_without_program(631, 640)), 1)

    def test_a_push_that_fails_is_sent_again(self) -> None:
        _ = self.move_readers()
        self.save_run_result()
        self.assertEqual(len(self.release_without_program(0, 11, 12, sent=False)), 2)
        self.assertEqual(len(self.release_without_program(13, 14)), 1)

    def test_nate_gets_no_push_without_a_waiting_message(self) -> None:
        _ = self.add_reader()
        self.save_run_result()
        self.assertEqual(self.release_without_program(*[0] * send.delivery_copy_limit()), [])
        # The reader has an old mailbox and got the message. The fault stays.
        self.assertEqual(self.outbox(), [])
        self.assertTrue((send.STATE / courier_alarm.FAULT).exists())
        with (mock.patch.object(courier_index, "find_courier", side_effect=ABSENT),
              mock.patch.object(send, "now", return_value=send.now() + timedelta(minutes=20))):
            self.assertEqual(self.send_report().outcome, "kept")
        self.assertEqual(self.release_without_program(25), [])
        self.assertEqual(len(self.release_without_program(31)), 1)

    def test_a_send_that_is_not_on_the_disk_waits_for_no_push(self) -> None:
        _ = self.move_readers()
        self.save_run_result()
        self.assertEqual(self.release_without_program(0), [])
        with (mock.patch.object(courier_index, "find_courier", side_effect=ABSENT),
              mock.patch.object(send, "now", return_value=send.now() + timedelta(minutes=11)),
              mock.patch.object(push_texts, "send_user_push") as push):
            self.assertEqual(self.send_report().outcome, "kept")
        push.assert_not_called()
        self.assertEqual(len(self.release_without_program(11)), 1)

    def test_a_program_that_starts_and_refuses_ends_the_fault(self) -> None:
        _ = self.move_readers()
        self.save_run_result()
        self.assertEqual(len(self.release_without_program(0, 11)), 1)
        self.answer(REFUSED)
        _ = self.release(minutes=12)
        send.queue_run_result(MEMBER, f"{RUN}-second", BODY)
        self.assertEqual(len(self.release_without_program(13, 24)), 1)

    def test_a_fault_in_the_alert_changes_no_send(self) -> None:
        _ = self.move_readers()
        self.save_run_result()
        self.assertEqual(self.release_without_program(0), [])
        for fault in (KeyError("waiting"), TypeError("bad text")):
            with (self.subTest(fault=fault), mock.patch.object(courier_index, "find_courier", side_effect=ABSENT),
                  mock.patch.object(push_texts, "render", side_effect=fault)):
                errors = self.release(minutes=11)
                self.assertEqual(errors.count(f"no alert for nate about cargo-courier: {fault}"), 1)
                self.assertEqual(len(self.outbox()), 1)
        (send.STATE / courier_alarm.FAULT).unlink()
        # This folder stops the read and the removal of the file.
        (send.STATE / courier_alarm.FAULT).mkdir(parents=True)
        self.assertEqual(self.release_without_program(0), [])
        self.assertEqual(len(self.outbox()), 1)
        _ = self.release(minutes=1)
        self.assertEqual(([call.body for call in self.sends()], self.outbox()), ([BODY], []))

    def test_nate_gets_no_push_when_the_alert_is_off(self) -> None:
        _ = self.move_readers()
        self.save_run_result()
        with mock.patch.object(switch, "allowed", return_value=False):
            self.assertEqual(self.release_without_program(0, 11), [])

    def test_a_message_goes_to_the_old_mailbox_after_a_rollback(self) -> None:
        self.answer(FAILED)
        self.save_run_result()
        self.assertEqual(self.send_report(*ONCE).outcome, "kept")
        _ = self.calls()
        self.clear_mailbox()
        for _ in range(2):
            _ = self.release()
        self.assertEqual((self.outbox(), self.calls()), ([], []))
        self.assertEqual(sum(delivery.text.count(BODY) for delivery in self.relayed), 2)

    def test_a_later_failure_saves_the_message_after_an_unknown_result(self) -> None:
        """No member can read a notice here."""
        self.answer(SILENT)
        self.assertEqual(self.send_report(*ONCE).outcome, "pending")
        self.assertEqual(self.outbox(), [])
        self.answer(FAILED)
        self.assertEqual(self.send_report(*ONCE).outcome, "kept")
        self.assertEqual([entry["text"] for entry in self.outbox()], [BODY])

    def test_the_program_gets_the_shown_sender_and_the_exact_text(self) -> None:
        text = f"--urgent is the first word.\n{BODY}"
        address = send.staff_queue_key(MEMBER)
        send.enqueue(send.Message(address, "--from", "", text, WORKER_KEY), "a fault", send.now(),
                     recipient=send.StableRecipient(address), kept_after_busy=True)
        with (mock.patch.dict("os.environ", {"CODEX_THREAD_ID": "019a0000-0000-7000-8000-000000000000"}),
              mock.patch.object(send, "run", return_value=(SAVED.exit_code, SAVED.text, "")) as run):
            _ = self.release()
        command, body, _ = cast(tuple[list[str], str, float], run.call_args.args)
        self.assertEqual((command[command.index("--from") + 1], "--urgent" in command, body), ("--from", False, text))
        self.assertNotIn("CODEX_THREAD_ID", cast(dict[str, str], run.call_args.kwargs["env"]))

    def test_a_second_send_names_the_first_sender(self) -> None:
        self.answer(FAILED)
        self.assertEqual(self.send_report("--urgent").outcome, "kept")
        first, = self.sends()
        self.answer(SAVED)
        _ = self.release()
        second, = self.sends()
        self.assertTrue(second.body.startswith("send.py kept this message and sent it again. Its sender is fixture ("), second.body)
        self.assertTrue(second.body.endswith(f"\n{BODY}"))
        self.assertIn("--urgent", second.arguments)
        self.assertNotEqual(first.option("--id"), second.option("--id"))

    def test_the_notices_of_send_py_end_with_an_unknown_result(self) -> None:
        self.answer(SILENT)
        with redirect_stderr(io.StringIO()):
            for _ in range(2):
                send.send_delay_notice(OWNER_KEY, "another member", BODY, "group-delay:fixture")
        self.assertEqual((len(self.outbox()), self.calls()), (1, []))
        errors = self.end_tries()
        self.assertEqual(self.outbox(), [])
        self.assertIn("Archived the message", errors)
        self.assertNotIn(OWNER_KEY, [delivery.to for delivery in self.relayed])
