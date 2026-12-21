"""Exercise design events on a temporary List."""
import multiprocessing
import os
import unittest
from concurrent.futures import ProcessPoolExecutor
from multiprocessing.synchronize import Barrier
from typing import override
from unittest.mock import patch

from scripts.production import list_records as records
from scripts.production import list_settings, record_store, test_the_list, the_list
from scripts.production.list_design import MockupChoice
from scripts.production.staff_rows_test_support import OTHER, RUNNER
from scripts.production.test_the_list import MORTY, START
from scripts.review_links import new_item_dialog

KEEPER = MORTY.id


take_barrier: Barrier


def prepare_take(barrier: Barrier) -> None:
    global take_barrier
    take_barrier = barrier


def compete(identity: str, run: str) -> str:
    try:
        _ = take_barrier.wait()
        _ = the_list.take_design(KEEPER, identity, RUNNER.id, run)
    except records.ListError as error:
        return str(error)
    return "started"


class DesignTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: test_the_list.TheListTests = test_the_list.TheListTests()
        self.store: record_store.NumberedRecords = records.item_store(KEEPER)

    @override
    def setUp(self) -> None:
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        # Both child processes use the List in the temporary home.
        _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
        list_settings.write_model(self.store.folder(), list_settings.Model.NEW)

    def add(self, kind: records.ItemType = records.ItemType.BUG,
            choice: MockupChoice = MockupChoice.FIRST) -> records.ListItem:
        changes: the_list.ItemChanges = {"item_type": kind}
        if kind is records.ItemType.SCHEDULED:
            changes["schedule"] = records.ScheduledRun(START, "Check the page.")
        return the_list.add(KEEPER, "Repair the page", owner=RUNNER.id, source="nate",
                            changes=changes, mockup=choice)

    def test_creation(self) -> None:
        for kind in records.ItemType:
            for choice in MockupChoice:
                with self.subTest(kind=kind, choice=choice):
                    saved = records.load(KEEPER, self.add(kind, choice).id)
                    if kind is records.ItemType.PLAN:
                        self.assertEqual(saved.design, records.DesignNeeded())
                    elif kind in (records.ItemType.BUG, records.ItemType.ENHANCEMENT, records.ItemType.FEATURE):
                        expected = records.DesignNeeded() if choice is MockupChoice.FIRST else records.DesignSkipped()
                        self.assertEqual(saved.design, expected)
                    else:
                        self.assertIs(saved.design, records.NoDesign.ABSENT)

        plan = the_list.add(KEEPER, "Group the sequence", owner=RUNNER.id, source="nate",
                            changes={"item_type": records.ItemType.PLAN}, has_plan_document=True)
        self.assertEqual(records.load(KEEPER, plan.id).design, records.DesignReady())
        agent = self.fixture.add(changes={"item_type": records.ItemType.BUG})
        self.assertIs(agent.design, records.NoDesign.ABSENT)

    def test_filing(self) -> None:
        for number, (requester, suffix, expected) in enumerate((
                (records.RequestedBy.NATE, new_item_dialog.MOCKUP_FIRST, records.DesignNeeded()),
                (records.RequestedBy.NATE, new_item_dialog.NO_MOCKUP, records.DesignSkipped()),
                (records.RequestedBy.NATE, "", records.NoDesign.ABSENT),
                (RUNNER.id, new_item_dialog.MOCKUP_FIRST, records.NoDesign.ABSENT),
                (RUNNER.id, new_item_dialog.NO_MOCKUP, records.NoDesign.ABSENT)), start=1):
            words = "Adjust the color." + ("\n\n" + suffix if suffix else "")
            with self.subTest(route="review", suffix=suffix):
                destination = the_list.file_review_item(
                    KEEPER, "Adjust the color", owner=RUNNER.id, producer=KEEPER, unit="", words=words,
                    evidence="", review_key=f"runner/C{number}", source="nate", requested_by=requester,
                    reservation=self.fixture.root / f"reservation-{number}", item_type=records.ItemType.FEATURE)
                saved = records.load(KEEPER, f"L{destination.number}")
                self.assertEqual((saved.latest_status, saved.design), (words, expected))
            with self.subTest(route="report", suffix=suffix):
                report = records.ListReport(records.ReportKind.BUG, f"bug/{number}", words)
                destination = the_list.file_report(KEEPER, report, "Adjust the color", owner=RUNNER.id,
                                                   producer=KEEPER, unit="", source="nate", requested_by=requester)
                saved = records.load(KEEPER, f"L{destination.number}")
                self.assertEqual((saved.report, saved.design), (report, expected))

    def test_old_model(self) -> None:
        list_settings.write_model(self.store.folder(), list_settings.Model.OLD)
        old = self.add()
        original = self.store.path(old.id).read_bytes()
        self.assertIs(old.design, records.NoDesign.ABSENT)
        baseline = test_the_list.TheListTests()
        try:
            baseline.setUp()
            same = baseline.add("Repair the page", changes={"item_type": records.ItemType.BUG})
            self.assertEqual(records.item_store(KEEPER).path(same.id).read_bytes(), original)
        finally:
            baseline.doCleanups()
        list_settings.write_model(self.store.folder(), list_settings.Model.NEW)
        with self.assertRaisesRegex(records.ListError, "none"):
            _ = the_list.take_design(KEEPER, old.id, RUNNER.id, "late")
        self.assertFalse(the_list.finish_design(KEEPER, old.id, "late"))
        self.assertEqual(self.store.path(old.id).read_bytes(), original)

    def test_events(self) -> None:
        keys = KEEPER, self.add().id
        list_settings.write_model(self.store.folder(), list_settings.Model.OLD)
        needed, skipped, ready = records.DesignNeeded(), records.DesignSkipped(), records.DesignReady()
        started = records.DesignStarted("first", START)
        again = records.DesignStarted("second", START)

        def picture(key: str, approved: bool) -> None:
            _ = the_list.save_image_answer(*keys, key, "Check the color.", image_id="abcdef123456", approved=approved)

        def hold(marks: frozenset[records.ItemMark]) -> None:
            _ = the_list.update(*keys, {"marks": marks}, source="morty")

        def take() -> records.ListItem:
            return the_list.take_design(*keys, RUNNER.id, "first")

        def restart() -> records.ListItem:
            return the_list.restart_design(*keys, RUNNER.id, "first", "second")

        def skip() -> records.ListItem:
            return the_list.choose_mockup(*keys, MockupChoice.NONE, "skip")

        def restore() -> records.ListItem:
            return the_list.choose_mockup(*keys, MockupChoice.FIRST, "restore")

        def queue() -> records.ListItem:
            list_settings.write_model(self.store.folder(), list_settings.Model.NEW)
            page = records.PageRequest("queue", "add-to-queue", "Add to queue")
            return the_list.queue_item(*keys, top=False, source=records.PAGE_SOURCE, page=page)

        for name, initial, event, expected in (
            ("skip", needed, skip, skipped),
            ("restore", skipped, restore, needed),
            ("repeat skip", needed, skip, needed),
            ("take", needed, take, started),
            ("repeat", started, take, started),
            ("hold", started, lambda: hold(frozenset({records.ItemMark.WAITING_ON_QUESTION})), started),
            ("release", started, lambda: hold(frozenset()), started),
            ("restart", started, restart, again),
            ("old result", again, lambda: the_list.finish_design(*keys, "first"), again),
            ("result", again, lambda: the_list.finish_design(*keys, "second"), ready),
            ("approve", ready, lambda: picture("approve", True), ready),
            ("feedback", ready, lambda: picture("feedback", False), needed),
            ("take again", needed, take, started),
            ("same owner", started, lambda: the_list.update(*keys, {"owner": RUNNER.id}, source="morty"), started),
            ("assign", started, lambda: the_list.update(*keys, {"owner": OTHER.id}, source="morty"), needed),
            ("take by new owner", needed, lambda: the_list.take_design(*keys, OTHER.id, "second"), again),
            ("move", again, lambda: the_list.move_owner(*keys, OTHER.id, RUNNER.id, source="morty"), needed),
            ("new run", needed, take, started),
            ("skip after take", started, lambda: the_list.choose_mockup(*keys, MockupChoice.NONE, "stop"), skipped),
            ("restore after take", skipped, lambda: the_list.choose_mockup(*keys, MockupChoice.FIRST, "again"), needed),
            ("continue", needed, take, started),
            ("pause", started, lambda: hold(frozenset({records.ItemMark.PAUSED, records.ItemMark.NEW_ANSWER})), started),
            ("queue", started, queue, started),
            ("start", started, lambda: the_list.work_on_now(*keys, "start"), started),
            ("finish after start", started, lambda: the_list.finish_design(*keys, "first"), ready),
        ):
            with self.subTest(event=name):
                before = records.load(*keys)
                self.assertEqual(before.design, initial)
                _ = event()
                saved = records.load(*keys)
                self.assertEqual(saved.design, expected)
                if name in ("skip", "restore", "take", "restart", "result"):
                    self.assertEqual(saved.unread_since, before.unread_since)
                if before.design != expected:
                    self.assertEqual([entry.what.fields["design"] for entry in saved.log[len(before.log):]
                                      if isinstance(entry.what, records.FieldChange) and "design" in entry.what.fields],
                                     [expected])
                if name == "hold":
                    with self.assertRaisesRegex(records.ListError, "Waiting on question"):
                        _ = restart()
                if name == "start":
                    self.assertEqual(saved.state, records.ItemState.WORKING)
                    self.assertEqual(saved.marks, {records.ItemMark.NEW_ANSWER})

    def test_refusals(self) -> None:
        keys = KEEPER, self.add().id
        for mark in (records.ItemMark.PAUSED, records.ItemMark.BLOCKED, records.ItemMark.NEEDS_ME,
                     records.ItemMark.WAITING_ON_QUESTION):
            with self.subTest(mark=mark):
                _ = the_list.update(*keys, {"marks": frozenset({mark})}, source="morty")
                with self.assertRaisesRegex(records.ListError, mark.value):
                    _ = the_list.take_design(*keys, RUNNER.id, "early")
        _ = the_list.update(*keys, {"marks": frozenset()}, source="morty")
        started = records.DesignStarted("current", START)
        for initial, reason in ((records.NoDesign.ABSENT, "none"), (records.DesignNeeded(), "needed"),
                                (started, "started current"), (records.DesignSkipped(), "skipped"),
                                (records.DesignReady(), "ready")):
            item = self.fixture.add() if initial is records.NoDesign.ABSENT else self.add()
            keys = KEEPER, item.id
            if isinstance(initial, records.DesignSkipped):
                _ = the_list.choose_mockup(*keys, MockupChoice.NONE, "skip")
            if isinstance(initial, (records.DesignStarted, records.DesignReady)):
                _ = the_list.take_design(*keys, RUNNER.id, "current")
            if isinstance(initial, records.DesignReady):
                self.assertTrue(the_list.finish_design(*keys, "current"))
            self.assertEqual(records.load(*keys).design, initial)
            with self.subTest(initial=initial):
                if not isinstance(initial, records.DesignNeeded):
                    with self.assertRaisesRegex(records.ListError, reason):
                        _ = the_list.take_design(*keys, RUNNER.id, "late")
                with self.assertRaisesRegex(records.ListError, reason):
                    _ = the_list.restart_design(*keys, RUNNER.id, "wrong", "late")
                if isinstance(initial, (records.DesignNeeded, records.DesignStarted)):
                    _ = the_list.queue_item(*keys, top=False, source="morty")
                    with self.assertRaisesRegex(records.ListError, "Queued"):
                        if isinstance(initial, records.DesignNeeded):
                            _ = the_list.take_design(*keys, RUNNER.id, "late")
                        else:
                            _ = the_list.restart_design(*keys, RUNNER.id, "current", "late")
                self.assertEqual(records.load(*keys).design, initial)

    def test_commands(self) -> None:
        identity = self.add().id

        def command(action: str, run: str, *extra: str) -> tuple[int, str, str]:
            return self.fixture.command("design-" + action, "--id", identity, "--run", run, *extra)

        code, _, message = command("take", "other")
        self.assertEqual(code, 1)
        self.assertIn("needed", message)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": RUNNER.current_session}):
            self.assertEqual(command("take", "one"), (0, "started one\n", ""))
            before = self.store.path(identity).read_bytes()
            self.assertEqual(command("take", "one"), (0, "started one\n", ""))
            for action, args in (("take", ()), ("restart", ("--ended", "wrong"))):
                code, output, message = command(action, "two", *args)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(f"started one at {START.isoformat()}", message)
            self.assertEqual(self.store.path(identity).read_bytes(), before)
            self.assertEqual(command("restart", "two", "--ended", "one"), (0, "started two\n", ""))
            self.assertEqual(command("ready", "one"), (0, f"unchanged: started two at {START.isoformat()}\n", ""))
            self.assertEqual(command("ready", "two"), (0, "ready\n", ""))
            self.assertEqual(command("ready", "two"), (0, "unchanged: ready\n", ""))

    def test_two_processes(self) -> None:
        identity = self.add().id
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(2, timeout=15)
        runs = ("one", "two")
        with ProcessPoolExecutor(2, mp_context=context, initializer=prepare_take, initargs=(barrier,)) as pool:
            results = list(pool.map(compete, (identity, identity), runs))
        self.assertEqual(results.count("started"), 1, results)
        winner = results.index("started")
        self.assertIn(f"started {runs[winner]} at {START.isoformat()}", results[1 - winner])
        self.assertEqual(records.load(KEEPER, identity).design, records.DesignStarted(runs[winner], START))
