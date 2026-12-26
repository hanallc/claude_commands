"""Check the daily workflow scan in a temporary List."""
from __future__ import annotations

import fcntl
import io
import os
import sys
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta
from pathlib import Path
from threading import Timer
from typing import override
from unittest.mock import patch

from scripts.agents import remote
from scripts.lib import conf, file_lock, operation_deadline
from scripts.lib.user_zone import user_zone
from scripts.production import list_exchange, list_records as r, list_settings, test_the_list, the_list, workflow_scan
from scripts.production import update_registration, workflow_scan_job as job
from scripts.production.issues import source_paths
from scripts.production.list_records import ItemState, ItemType
from scripts.production.scan_days import DayResult
from scripts.production.staff_rows_test_support import RUNNER
from scripts.production.test_the_list import MORTY, START


KEEPER = MORTY.id
CAUSE = "state/task/new"


class WorkflowScanJobTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()
        self.sent: list[tuple[str, r.RunNotice]] = []

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
        config = self.fixture.list_config
        defaults = conf.repository_root() / "config"
        with config.open("a") as settings:
            _ = settings.write(f"workflow_scan.owner={RUNNER.id}\n")
            for key, value in (("clean_days", 14), ("question_after_days", 30), ("limit_seconds", 15)):
                _ = settings.write(f"# whole: 1..\nworkflow_scan.{key}={value}\n")
        _ = config.with_name("workflow.conf").write_text((defaults / "workflow.conf").read_text())
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        self.enterContext(test_the_list.accept_scheduled_sends(lambda key, kind: self.sent.append((key, kind))))

    def state(self) -> job.ScanState:
        state = job.read_state(r.folder(KEEPER))
        assert isinstance(state, job.ScanState)
        return state

    def numbers(self, kind: ItemType) -> set[int]:
        items = (r.load(KEEPER, path.stem) for path in r.folder(KEEPER).glob("L*.md"))
        return {item.number for item in items if r.recorded_item_type(item) is kind}

    def fire(self, day: int) -> None:
        with patch.object(the_list, "now", return_value=START + timedelta(days=day)):
            the_list.fire_scheduled(test_the_list.UPKEEP_INTERVAL)

    def next_start(self) -> datetime:
        schedule = r.load(KEEPER, f"L{self.state().scheduled}").schedule
        assert isinstance(schedule, r.ScheduledSeries)
        pending = schedule.next_run()
        assert isinstance(pending, r.SeriesRun)
        return pending.run.start

    def check_settled(self, day: int) -> None:
        moment = START + timedelta(days=day)
        self.assertEqual(self.state().days[-1].day, moment.astimezone(user_zone()).date())
        self.assertGreater(self.next_start(), moment)

    def ordinary(self, day: int) -> r.ListItem:
        run = r.ScheduledRun(START + timedelta(days=day), "Read the chart.")
        return self.fixture.add(changes={"item_type": ItemType.SCHEDULED, "schedule": run})

    def check_notices(self, item: r.ListItem) -> None:
        self.assertEqual(self.sent, [(item.id, r.RunNotice.OWNER_START), (item.id, r.RunNotice.PRODUCER_START)])
        self.sent.clear()

    def legacy_task(self) -> r.ListItem:
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.OLD)
        item = self.fixture.add(changes={"item_type": ItemType.TASK})
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)
        return item

    def test_ordinary_run_without_scan_state(self) -> None:
        self.enterContext(test_the_list.fixed_scheduled_clock())
        run = r.ScheduledRun(START, "Read the chart.")
        item = self.fixture.add(changes={"item_type": ItemType.SCHEDULED, "schedule": run})
        self.fire(0)
        self.fire(0)
        saved = r.load(KEEPER, item.id)
        self.assertEqual(saved.state, ItemState.WORKING)
        self.assertEqual([delivery.run for delivery in saved.run_deliveries], [run])
        self.assertEqual(self.sent, [(item.id, r.RunNotice.OWNER_START), (item.id, r.RunNotice.PRODUCER_START)])
        self.assertIs(job.read_state(r.folder(KEEPER)), job.NoScan.ABSENT)
        self.sent.clear()
        scan = job.start(KEEPER)
        assert isinstance(scan, r.ListItem)
        path = r.folder(KEEPER) / ".workflow-scan.json"
        for damage in ("{}", "{"):
            with self.subTest(damage=damage), redirect_stderr(io.StringIO()) as errors:
                _ = path.write_text(damage)
                ordinary = self.ordinary(0)
                self.fire(0)
                self.check_notices(ordinary)
                self.assertEqual(r.load(KEEPER, scan.id).run_deliveries, ())
                self.assertIn(path.name, errors.getvalue())

    def test_old_model_never_starts_the_scan(self) -> None:
        folder = r.folder(KEEPER)
        list_settings.write_model(folder, list_settings.Model.OLD)
        self.assertIs(job.start(KEEPER), job.NoScan.ABSENT)
        self.assertIs(job.read_state(folder), job.NoScan.ABSENT)
        self.assertEqual(list(folder.glob("L*.md")), [])
        list_settings.write_model(folder, list_settings.Model.NEW)
        scan = job.start(KEEPER)
        assert isinstance(scan, r.ListItem)
        list_settings.write_model(folder, list_settings.Model.OLD)
        self.fire(0)
        saved = r.load(KEEPER, scan.id)
        self.assertEqual(saved.state, scan.state)
        self.assertEqual(saved.run_deliveries, ())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state().days, ())
        list_settings.write_model(folder, list_settings.Model.NEW)
        self.fire(0)
        self.check_settled(0)

    def test_clean_days_end_the_series_once(self) -> None:
        config = self.fixture.list_config
        _ = config.write_text(config.read_text().replace("series_run_limit=730", "series_run_limit=1"))
        item = job.start(KEEPER)
        assert isinstance(item, r.ListItem)
        self.assertEqual(job.start(KEEPER), item)
        self.assertEqual(self.numbers(ItemType.SCHEDULED), {item.number})
        self.assertIsInstance(item.schedule, r.ScheduledSeries)
        self.fire(0)
        first = START.astimezone(user_zone()).date()
        self.assertEqual(self.state().days, (DayResult(first, 0),))
        self.assertEqual(r.load(KEEPER, item.id).run_deliveries, ())
        for day in range(1, 13):
            self.fire(day)
        self.assertEqual(self.numbers(ItemType.TASK), set())
        self.fire(13)
        self.fire(14)
        state = self.state()
        self.assertTrue(state.ended)
        self.assertEqual(len(state.days), 14)
        self.assertEqual(self.numbers(ItemType.TASK), {state.task})
        task = r.load(KEEPER, f"L{state.task}")
        self.assertEqual(task.owner, RUNNER.id)
        for name in ("workflow_scan.py", "scan_days.py", "workflow_scan_job.py", "the_list.conf"):
            self.assertIn(name, task.description)
        closed = r.load(KEEPER, item.id)
        self.assertEqual(closed.state, ItemState.CLOSED)
        self.assertIn(task.id, closed.closing_words)
        self.assertEqual(self.sent, [])

    def test_causes_keep_separate_bugs_and_reopen_the_original(self) -> None:
        first = self.legacy_task()
        _ = job.start(KEEPER)
        self.fire(0)
        self.assertEqual(self.state().days[0].findings, 1)
        number = self.state().bugs[CAUSE]
        identity = f"L{number}"
        bug = r.load(KEEPER, identity)
        self.assertEqual(bug.owner, RUNNER.id)
        self.assertIn(CAUSE, bug.description)
        self.assertIn(first.id, bug.description)
        second = self.legacy_task()
        with patch.object(job, "_settle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.fire(1)
        updated = r.load(KEEPER, identity)
        self.assertTrue(any(second.id in str(entry.what) for entry in updated.log[len(bug.log):]))
        self.assertEqual(self.numbers(ItemType.BUG), {number})
        _ = the_list.close(KEEPER, identity, "Complete.", source="nate")
        self.fire(1)
        self.check_settled(1)
        self.assertEqual(r.load(KEEPER, identity).state, ItemState.CLOSED)
        self.fire(2)
        self.assertEqual(r.load(KEEPER, identity).state, ItemState.NEW)
        for item in (first, second, updated):
            _ = the_list.close(KEEPER, item.id, "Complete.", source="nate")
        self.fire(3)
        self.assertEqual(self.state().days[-1].findings, 0)
        third = self.legacy_task()
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.OLD)
        _ = self.fixture.add(changes={"item_type": ItemType.ENHANCEMENT, "state": ItemState.WORKING})
        list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)
        # Damage the first Bug between the scan and the writes for these two causes.
        findings = workflow_scan.scan(KEEPER)
        store = r.item_store(KEEPER)
        fields, body = store.read(identity)
        store.write(identity, {**fields, "marks": '["Unknown"]'}, body)
        with patch.object(workflow_scan, "scan", return_value=findings), redirect_stderr(io.StringIO()) as errors:
            self.fire(4)
        self.assertEqual(self.next_start(), START + timedelta(days=4))
        self.assertIn(identity, errors.getvalue())
        store.write(identity, fields, body)
        bugs = self.state().bugs
        self.assertEqual(bugs[CAUSE], number)
        self.assertEqual(set(bugs), {CAUSE, "step_missing/code/none"})
        self.assertEqual(len(set(bugs.values())), 2)
        self.assertEqual(self.numbers(ItemType.BUG), set(bugs.values()))
        self.fire(5)
        reopened = r.load(KEEPER, identity)
        self.assertEqual(reopened.state, ItemState.NEW)
        self.assertTrue(any(third.id in str(entry.what) for entry in reopened.log[len(updated.log):]))

    def test_question_after_thirty_days(self) -> None:
        _ = self.legacy_task()
        _ = job.start(KEEPER)
        self.fire(29)
        self.check_settled(29)
        self.assertEqual(self.numbers(ItemType.QUESTION), set())
        with (patch.object(the_list, "_save_new_exchanges", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.fire(30)
        self.assertEqual(self.state().days[-1].day, (START + timedelta(days=30)).astimezone(user_zone()).date())
        reserved = self.state().question
        key = f"question/{RUNNER.id}/L{reserved}.md"
        self.assertIsInstance(the_list.exchange_reservation(key), the_list.ExchangeDestination)
        self.assertEqual(self.numbers(ItemType.QUESTION), set())
        self.assertEqual(self.next_start(), START + timedelta(days=30))
        self.fire(30)
        self.check_settled(30)
        number = self.state().question
        self.assertNotEqual(number, reserved)
        self.assertEqual(self.numbers(ItemType.QUESTION), {number})
        question = r.load(KEEPER, f"L{number}")
        metadata = update_registration.read_question_metadata(question.id, question.question_registration)
        self.assertEqual(metadata.fields["review_id"], question.id)
        self.assertEqual([entry.direction for entry in the_list.question_item_exchanges(question)],
                         [list_exchange.Direction.QUESTION_TO_NATE])
        self.fire(31)
        self.check_settled(31)
        self.assertEqual(self.numbers(ItemType.QUESTION), {number})
        self.assertFalse(self.state().ended)

    def test_retry_uses_the_reserved_bug_number(self) -> None:
        _ = self.legacy_task()
        _ = job.start(KEEPER)
        with patch.object(the_list, "save_item", side_effect=InterruptedError("Stopped before the item write.")):
            self.fire(0)
        reserved = self.state().bugs[CAUSE]
        self.assertEqual(self.numbers(ItemType.BUG), set())
        self.fire(0)
        self.assertEqual(self.numbers(ItemType.BUG), {reserved})
        self.assertEqual(self.state().bugs[CAUSE], reserved)
        self.assertEqual(len(self.state().days), 1)
        with patch.object(job, "_settle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.fire(1)
        moved = START + timedelta(days=2, hours=-1)
        code, output, errors = self.fixture.command("update", "--id", f"L{self.state().scheduled}", "--source", "nate",
                                                  "--scope", "this", "--start", moved.isoformat())
        self.assertEqual(code, 0, output + errors)
        self.assertEqual(self.next_start(), moved)
        self.fire(2)
        self.check_settled(2)

    def test_a_fault_of_the_scan_code_stops_no_other_item(self) -> None:
        scan = job.start(KEEPER)
        assert isinstance(scan, r.ListItem)
        for model in (list_settings.Model.OLD, list_settings.Model.NEW):
            with (self.subTest(model=model), patch.dict(sys.modules, {job.__name__: None}),
                  redirect_stderr(io.StringIO()) as errors):
                list_settings.write_model(r.folder(KEEPER), list_settings.Model.NEW)
                ordinary = self.ordinary(0)
                list_settings.write_model(r.folder(KEEPER), model)
                self.fire(0)
                self.check_notices(ordinary)
                self.assertEqual("ModuleNotFoundError" in errors.getvalue(), model is list_settings.Model.NEW)
                self.assertEqual(self.next_start(), START)

    def test_a_run_stays_due_until_each_cause_has_its_bug(self) -> None:
        _ = self.legacy_task()
        _ = job.start(KEEPER)
        with patch.object(the_list, "add", side_effect=OSError("No write.")), redirect_stderr(io.StringIO()) as errors:
            self.fire(0)
        self.assertIn("No write.", errors.getvalue())
        self.assertEqual(self.next_start(), START)
        self.fire(0)
        self.check_settled(0)
        self.assertEqual(self.numbers(ItemType.BUG), {self.state().bugs[CAUSE]})

    def test_a_new_day_keeps_the_findings_without_a_bug(self) -> None:
        first = self.legacy_task()
        _ = job.start(KEEPER)
        with patch.object(the_list, "add", side_effect=OSError("No write.")), redirect_stderr(io.StringIO()):
            self.fire(0)
        _ = the_list.close(KEEPER, first.id, "Complete.", source="nate")
        self.fire(1)
        self.check_settled(1)
        self.assertEqual([day.findings for day in self.state().days], [1, 0])
        self.assertIn(first.id, r.load(KEEPER, f"L{self.state().bugs[CAUSE]}").description)

    def test_a_wrong_number_in_the_state_claims_no_other_item(self) -> None:
        scan = job.start(KEEPER)
        assert isinstance(scan, r.ListItem)
        ordinary = self.ordinary(0)
        state = self.state()
        state.scheduled = ordinary.number
        state.save(r.folder(KEEPER))
        with redirect_stderr(io.StringIO()) as errors:
            self.fire(0)
        self.check_notices(ordinary)
        self.assertIn(f"does not name {scan.id}", errors.getvalue())
        self.assertEqual(r.load(KEEPER, scan.id), scan)

    def test_a_scan_item_without_a_repeat_starts_once_for_its_owner(self) -> None:
        scan = job.start(KEEPER)
        assert isinstance(scan, r.ListItem)
        code, output, errors = self.fixture.command("update", "--id", scan.id, "--source", "nate", "--scope", "all",
                                                    "--repeat", "")
        self.assertEqual(code, 0, output + errors)
        self.assertIsInstance(r.load(KEEPER, scan.id).schedule, r.ScheduledRun)
        self.fire(0)
        self.check_notices(scan)
        self.fire(0)
        self.assertEqual(self.sent, [])
        saved = r.load(KEEPER, scan.id)
        self.assertEqual((saved.state, len(saved.run_deliveries)), (ItemState.WORKING, 1))

    def test_timeout_leaves_the_run_due(self) -> None:
        config = self.fixture.list_config
        _ = config.write_text(config.read_text().replace("workflow_scan.limit_seconds=15", "workflow_scan.limit_seconds=1"))

        def slow(folder: Path, pattern: str, *, sources: list[Path]) -> list[Path]:
            self.check_notices(ordinary)
            with file_lock.exclusive(r.item_store(KEEPER).lock_path(), wait=False) as lock:
                self.assertIs(lock, file_lock.LockResult.ACQUIRED)
            self.assertLessEqual(operation_deadline.remaining(), 1)
            time.sleep(1.1)
            return source_paths(folder, pattern, sources=sources)

        _ = job.start(KEEPER)
        ordinary = self.ordinary(0)
        with patch.object(workflow_scan, "source_paths", side_effect=slow) as paths:
            self.fire(0)
        paths.assert_called_once()
        self.assertEqual(self.state().days, ())
        self.assertEqual(self.next_start(), START)
        self.fire(0)
        self.assertEqual(self.state().days, (DayResult(START.astimezone(user_zone()).date(), 0),))
        _ = the_list.close(KEEPER, ordinary.id, "Complete.", source="nate")
        ordinary = self.ordinary(30)
        due = self.next_start()
        path = update_registration.outstanding_path_for_owner(RUNNER.id).with_suffix(".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            # Release the lock even if the job waits for it.
            release = Timer(1.5, fcntl.flock, args=(holder, fcntl.LOCK_UN))
            release.start()
            try:
                self.fire(30)
                self.assertTrue(release.is_alive())
            finally:
                release.cancel()
                release.join()
        self.check_notices(ordinary)
        self.assertEqual(self.next_start(), due)
        self.assertEqual(self.numbers(ItemType.QUESTION), set())
        self.fire(30)
        self.check_settled(30)
        self.assertEqual(self.numbers(ItemType.QUESTION), {self.state().question})
