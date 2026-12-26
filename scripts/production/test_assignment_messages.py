"""Check delivery after a command stops between the List write and the receipt."""

import subprocess
import unittest
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import cast, override
from unittest.mock import patch

from scripts.message import send
from scripts.production import list_records, list_settings, staff, test_the_list, the_list
from scripts.production.staff_rows_test_support import OTHER, OWNER, RUNNER
from scripts.production.test_the_list import BOB, MORTY, START
from scripts.review_links import list_page, new_item


class AssignmentMessagesTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()
        self.delivered: list[tuple[str, str, bool]] = []
        self.attempts: list[str] = []

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.send_patch.stop()
        _ = self.enterContext(patch.object(send, "STATE", self.fixture.root / "messages"))
        _ = self.enterContext(patch.object(send, "send_with_membership", side_effect=self.transport))
        _ = self.enterContext(patch.object(subprocess, "run", side_effect=self.sender))

    def transport(self, options: send.Options) -> send.Result:
        self.delivered.append((options.to, options.text or "", options.urgent))
        return send.Result("sent", "delivered")

    def sender(self, command: list[str], *, input: str, **options: object) -> subprocess.CompletedProcess[str]:
        del options
        message = send.parse([*command[2:], "--text", input])
        assert message.key
        self.attempts.append(message.key)
        if message.urgent:
            self.assertTrue(message.review_delivery)
            self.assertEqual(message.recipient_identity, send.LogicalRecipientIdentity(message.to))
            self.assertIsNotNone(message.repeat_minutes)
            result = self.transport(message)
        else:
            self.assertTrue(message.once_per_key)
            result = send.send_once(message, message.key)
        return subprocess.CompletedProcess(command, 0, f"{result.outcome.upper()}: {result.detail}", "")

    def scheduled(self) -> None:
        schedule = list_records.ScheduledRun(START + timedelta(days=1), "Check the plan.")
        filing = new_item.ScheduledFiling(MORTY.id, RUNNER, OTHER.id, schedule, RUNNER.name, ("", ""))
        save = cast(Callable[[new_item.ScheduledFiling, str, list_records.ListRequester, staff.StaffSnapshot],
                             tuple[list_records.ListItem, str]], getattr(new_item, "_save_scheduled"))
        _ = save(filing, new_item.SOURCE, list_records.RequestedBy.NATE, staff.snapshot())

    def add_item(self) -> tuple[int, str, str]:
        return self.fixture.command("add", "--item-type", "Task", "--title", "Check the plan",
                                    "--owner", RUNNER.id, "--producer", OTHER.id, "--source", MORTY.name)

    def recover(self) -> None:
        list_page.recover_pending(self.fixture.root / "reviews")

    def test_recovery_after_the_item_write(self) -> None:
        def update() -> None:
            _ = self.fixture.command("update", "--id", "L2", "--producer", OTHER.id, "--source", MORTY.name)

        def start() -> None:
            list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
            _ = self.fixture.command("add", "--item-type", "Task", "--title", "Check the plan",
                                     "--owner", OWNER.id, "--source", MORTY.name)

        commands: tuple[Callable[[], object], ...] = (self.add_item, update, self.scheduled, start, start)
        for number, command in enumerate(commands, 1):
            with self.subTest(command=command.__name__):
                if number == 2:
                    _ = self.fixture.add("Check the plan")
                with patch.object(subprocess, "run", side_effect=SystemExit), self.assertRaises(SystemExit):
                    _ = command()
                item = list_records.load(MORTY.id, f"L{number}")
                notices = the_list.feedback_requests(item)
                if command is start:
                    self.assertEqual(list(notices), [f"list-start:{MORTY.id}:{item.id}"])
                    self.assertIs(the_list.feedback_notice_time(item), list_records.NoTimestamp.UNSET)
                    if number == 5:
                        _ = the_list.close(MORTY.id, item.id, "Done.", source="nate")
                        self.recover()
                        self.assertFalse(self.attempts)
                        self.assertFalse(the_list.feedback_requests(list_records.load(MORTY.id, item.id)))
                        continue
                    self.recover()
                    self.recover()
                    self.assertEqual(self.attempts, list(notices))
                    self.assertEqual(self.delivered, [(OWNER.id, f"Start {item.id}: Check the plan", False)])
                    self.attempts.clear()
                    self.delivered.clear()
                    continue
                self.assertEqual(len(notices), 2)
                self.assertIs(the_list.feedback_notice_time(item), list_records.NoTimestamp.UNSET)
                self.recover()
                self.recover()
                self.assertEqual(self.attempts, list(notices))
                producer, owner = self.delivered
                self.assertEqual((producer[0], owner[0]), (OTHER.id, RUNNER.id))
                self.assertIn(f"You are the producer of item {number}: Check the plan.", producer[1])
                self.assertIn(f"{OTHER.name} is the producer of item {number}: Check the plan.", owner[1])
                self.assertEqual((producer[2], owner[2]), (number == 3, number == 3))
                self.delivered.clear()
                self.attempts.clear()

    def test_recovery_discards_replaced_recipients(self) -> None:
        with patch.object(subprocess, "run", side_effect=SystemExit), self.assertRaises(SystemExit):
            _ = self.add_item()
        item = list_records.load(MORTY.id, "L1")
        self.assertEqual(len(the_list.feedback_requests(item)), 2)
        changed = replace(item, producer=BOB.id, owner=OWNER.id)
        the_list.save_item(list_records.item_store(MORTY.id), changed, previous_producer=item.producer)
        self.recover()
        self.assertEqual(self.attempts, [])
        recovered = list_records.load(MORTY.id, item.id)
        self.assertEqual(recovered.log, tuple(entry for entry in item.log if not isinstance(entry.what, list_records.PageFeedback)))

    def test_recovery_after_delivery_before_the_list_receipt(self) -> None:
        def stop(command: list[str], *, input: str, **options: object) -> None:
            _ = self.sender(command, input=input, **options)
            raise SystemExit

        with patch.object(subprocess, "run", side_effect=stop), self.assertRaises(SystemExit):
            _ = self.add_item()
        self.assertEqual(len(self.delivered), 1)
        self.recover()
        self.recover()
        self.assertEqual([recipient for recipient, _, _ in self.delivered], [OTHER.id, RUNNER.id])
        self.assertEqual(len(self.attempts), 3)
        self.assertEqual(self.attempts[0], self.attempts[1])

    def test_failed_send_reports_the_error_and_retries_at_startup(self) -> None:
        with patch.object(subprocess, "run", side_effect=OSError("offline")):
            status, output, error = self.add_item()
        self.assertEqual((status, output), (1, "L1\n"))
        self.assertIn(f"The producer notice to {OTHER.id} failed. offline", error)
        self.assertIn(f"The showrunner notice to {RUNNER.id} failed. offline", error)
        self.recover()
        self.assertEqual([recipient for recipient, _, _ in self.delivered], [OTHER.id, RUNNER.id])
