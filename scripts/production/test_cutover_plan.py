"""Check the List cutover plan and the faults in its result."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from scripts.production import list_exchange, repeat_rule
from scripts.production.cutover_plan import ChangeReason, Fault, FaultKind, PlannedChange, faults, plan_changes
from scripts.production.list_records import (
    DesignReady, FieldChange, ItemChange, ItemDependency, ItemMark, ItemState, ItemType, NoSchedule,
    ListReport, NativeQuestionItem, NoItemType, NoQuestionItem, QuestionItemKind, ReportKind, ScheduledRun,
    ScheduledSeries, StepStarted, shown_step,
)
from scripts.production.staff import StaffId
from scripts.production.step_events import first_step, transition
from scripts.production.test_step_events import OWNER, START, WORKING, WRITING
from scripts.production.the_list import AFTER_CONDITION, FOLLOW_SOURCE

MOMENT = datetime(2026, 12, 23, tzinfo=UTC)
SOURCE = "the List cutover"
LINK = ItemDependency(17, AFTER_CONDITION)
MARKS = frozenset({ItemMark.BLOCKED, ItemMark.PAUSED})
BLOCKED = replace(WORKING, number=8, state=ItemState.QUEUED, marks=MARKS, blocked_by=(LINK,),
                  unit="sneezy", design=DesignReady())
RUN = ScheduledRun(MOMENT + timedelta(hours=4), "Check the page.")
MOVED = ItemChange(START, FieldChange("Updated", {"state": ItemState.SCHEDULED, "schedule": RUN}), FOLLOW_SOURCE)
SCHEDULED = replace(WORKING, number=4, state=ItemState.SCHEDULED, blocked_by=(LINK,), schedule=RUN, log=(MOVED,))
QUESTION = replace(WORKING, number=6, item_type=ItemType.QUESTION)
TASK = replace(SCHEDULED, number=7, item_type=ItemType.TASK)
ASK = list_exchange.Message("ask", OWNER, "Which page should I check?", START)
EXCHANGE = list_exchange.FiledExchange(
    list_exchange.Source.STAFF_QUESTION, "question/9", ASK.id, list_exchange.Direction.QUESTION_TO_NATE,
    ASK.words, START, OWNER, list_exchange.Nate.USER, list_exchange.QuestionWithoutAnswer.OPEN,
)
TO_NATE = replace(
    QUESTION, number=9, state=ItemState.NEW, title=ASK.words, marks=frozenset({ItemMark.NEEDS_ME}),
    native_question=NativeQuestionItem(QuestionItemKind.TO_NATE, EXCHANGE.source_key), filed_exchanges=(EXCHANGE,),
    conversation=list_exchange.Conversation(list_exchange.ConversationOrigin.TO_NATE, ASK.id,
                                            list_exchange.ConversationTurn.NATE, (ASK,)),
    log=(ItemChange(START, FieldChange("Added", {"state": ItemState.NEW}), "worker"),),
)


class CutoverPlanTests(unittest.TestCase):
    def check_log(self, change: PlannedChange) -> ItemChange:
        entry = change.after.log[-1]
        self.assertEqual(change.after.log[:-1], change.before.log)
        self.assertEqual((entry.time, entry.source), (MOMENT, SOURCE))
        return entry

    def test_working_types(self) -> None:
        question = replace(WORKING, item_type=NoItemType.ABSENT, report=ListReport(ReportKind.BUG, "key", "Bug"),
                           keyless_question_kind=QuestionItemKind.TO_NATE)
        with self.subTest(question="plan"):
            self.assertEqual(plan_changes([question], MOMENT), ())
        with self.subTest(question="faults"):
            self.assertEqual(faults([question], (), [question]), ())

        old = ItemChange(START, replace(WRITING, working_count=2), "worker")
        for kind in ItemType:
            with self.subTest(kind=kind):
                item = replace(WORKING, item_type=kind, log=(old,))
                changes = plan_changes([item], MOMENT)
                if kind in (ItemType.QUESTION, ItemType.PLAN):
                    self.assertEqual(changes, ())
                    self.assertEqual(faults([item], (), [item]), ())
                    continue
                change, = changes
                self.assertEqual(change.before, item)
                self.assertEqual(change.reasons, (ChangeReason.FIRST_STEP,))
                self.assertEqual(replace(change.after, log=item.log), item)
                event = self.check_log(change).what
                assert isinstance(event, StepStarted)
                self.assertEqual((event.event_id, event.working_count, event.started), ("cutover-1-3", 3, MOMENT))
                self.assertEqual(event.step, first_step(kind))
                self.assertEqual(shown_step(change.after), first_step(kind))

    def test_plan_and_second_run(self) -> None:
        before = (BLOCKED, QUESTION, TO_NATE, SCHEDULED, TASK, WORKING)
        changes = plan_changes(iter(before), MOMENT)
        self.assertEqual(changes, plan_changes(before, MOMENT))
        self.assertEqual([change.before for change in changes], [WORKING, SCHEDULED, BLOCKED, TO_NATE])
        step, run, mark, question = changes
        self.assertEqual(question.reasons, (ChangeReason.QUESTION_WORKING,))
        self.assertEqual(question.after, replace(TO_NATE, state=ItemState.WORKING, working_count=4))
        self.assertEqual(run.reasons, (ChangeReason.AFTER_RUN,))
        self.assertEqual(mark.reasons, (ChangeReason.LINK_MARK,))
        for change, expected, fields in (
            (run, replace(SCHEDULED, state=ItemState.QUEUED, not_before=RUN.start, schedule=NoSchedule.UNSET),
             {"state", "not_before", "schedule"}),
            (mark, replace(BLOCKED, marks=frozenset({ItemMark.PAUSED})), {"marks"}),
        ):
            with self.subTest(reason=change.reasons):
                self.assertEqual(replace(change.after, log=expected.log, updated=expected.updated), expected)
                event = self.check_log(change).what
                assert isinstance(event, FieldChange)
                self.assertEqual(set(event.fields), fields)
        after = (step.after, run.after, mark.after, QUESTION, TASK, question.after)
        self.assertEqual(faults(iter(before), iter(changes), iter(after)), ())
        self.assertEqual(plan_changes(after, MOMENT + timedelta(days=1)), ())

    def test_question_kinds(self) -> None:
        keyless = replace(TO_NATE, item_type=NoItemType.ABSENT, native_question=NoQuestionItem.ORDINARY,
                          report=ListReport(ReportKind.BUG, "key", "Bug"),
                          keyless_question_kind=QuestionItemKind.TO_NATE)
        from_nate = NativeQuestionItem(QuestionItemKind.FROM_NATE, "submission/question/9")
        for case, item, reasons in (
            ("native", TO_NATE, (ChangeReason.QUESTION_WORKING,)),
            ("keyless", keyless, (ChangeReason.QUESTION_WORKING,)),
            ("from nate", replace(TO_NATE, native_question=from_nate), ()),
            ("work with an exchange", replace(TO_NATE, item_type=ItemType.BUG), ()),
            ("closed", replace(TO_NATE, state=ItemState.CLOSED, closed=MOMENT), ()),
        ):
            with self.subTest(case=case):
                changes = plan_changes([item], MOMENT)
                self.assertEqual(tuple(reason for change in changes for reason in change.reasons), reasons)
                if reasons:
                    change, = changes
                    self.assertEqual(transition(item, change.after, MOMENT, SOURCE), change.after)

    def test_after_run_with_link_mark(self) -> None:
        item = replace(SCHEDULED, marks=MARKS)
        change, = plan_changes([item], MOMENT)
        self.assertEqual(change.reasons, (ChangeReason.AFTER_RUN, ChangeReason.LINK_MARK))
        self.assertEqual(change.after.marks, frozenset({ItemMark.PAUSED}))
        self.assertEqual(change.after.blocked_by, (LINK,))
        self.assertEqual(change.after.not_before, RUN.start)
        self.assertEqual(plan_changes([change.after], MOMENT), ())

    def test_manual_schedule(self) -> None:
        manual = replace(SCHEDULED, log=(replace(MOVED, source="owner"),))
        self.assertEqual(plan_changes([manual], MOMENT), ())
        self.assertEqual(faults([manual], (), [manual]), ())

    def test_mark_history(self) -> None:
        words = "Check the file."
        with_words = ItemChange(START, FieldChange("Updated", {"marks": MARKS, "next_step": words}), "owner")
        blocked = frozenset({ItemMark.BLOCKED})
        initial = ItemChange(START, FieldChange("Updated", {"marks": blocked, "next_step": words}), "owner")
        cleared = ItemChange(START, FieldChange("Updated", {"marks": frozenset({ItemMark.PAUSED})}), "owner")
        mark_only = ItemChange(START, FieldChange("Updated", {"marks": MARKS}), "owner")
        later = ItemChange(START, FieldChange("Updated", {"title": BLOCKED.title}), "owner")
        added = ItemChange(START, FieldChange("Added", {"marks": MARKS, "next_step": words}), "owner")
        for history, reasons in (
            ((mark_only, with_words, later), ()),
            ((with_words, mark_only, later), ()),
            ((initial, mark_only), ()),
            ((with_words, cleared, mark_only), (ChangeReason.LINK_MARK,)),
            ((added,), (ChangeReason.LINK_MARK,)),
        ):
            with self.subTest(history=history):
                item = replace(BLOCKED, log=history, next_step=words)
                changes = plan_changes([item], MOMENT)
                self.assertEqual(tuple(reason for change in changes for reason in change.reasons), reasons)

    def test_other_blocks_stay(self) -> None:
        for item in (
            replace(BLOCKED, blocked_by=()),
            replace(BLOCKED, blocked_by=(LINK, ItemDependency(21, "Check the file."))),
            replace(BLOCKED, marks=frozenset({ItemMark.PAUSED})),
            replace(BLOCKED, state=ItemState.WORKING, log=(ItemChange(START, WRITING, "worker"),)),
        ):
            with self.subTest(item=item):
                self.assertEqual(plan_changes([item], MOMENT), ())

    def test_faults(self) -> None:
        lost = replace(QUESTION, number=10)
        added = replace(QUESTION, number=11)
        before = (WORKING, SCHEDULED, BLOCKED, QUESTION, TO_NATE, lost)
        changes = plan_changes(before, MOMENT)
        other = StaffId("00000000-0000-4000-8000-000000000002")
        after = (WORKING, SCHEDULED, replace(BLOCKED, marks=frozenset()), replace(QUESTION, owner=other), TO_NATE, added)
        self.assertCountEqual(faults(iter(before), iter(changes), iter(after)), (
            Fault(1, FaultKind.CHANGE_NOT_MADE),
            Fault(1, FaultKind.STEP_MISSING),
            Fault(4, FaultKind.CHANGE_NOT_MADE),
            Fault(4, FaultKind.RUN_KEPT),
            Fault(8, FaultKind.CHANGE_NOT_MADE),
            Fault(6, FaultKind.UNPLANNED_CHANGE),
            Fault(6, FaultKind.OWNER_CHANGED),
            Fault(9, FaultKind.CHANGE_NOT_MADE),
            Fault(10, FaultKind.RECORD_LOST),
            Fault(11, FaultKind.RECORD_ADDED),
        ))

        local = replace(RUN, start=RUN.start.astimezone(ZoneInfo("America/New_York")))
        series = ScheduledSeries(local, repeat_rule.parse("FREQ=DAILY;COUNT=120"), 730)
        fixed = replace(series, first=replace(local, start=datetime.fromisoformat(local.start.isoformat())))
        manual = replace(SCHEDULED, schedule=series, log=())
        working = replace(WORKING, schedule=series)
        change, = plan_changes([working], MOMENT)
        for source, expected, plan, fault in (
            (manual, manual, (), FaultKind.UNPLANNED_CHANGE),
            (working, change.after, (change,), FaultKind.CHANGE_NOT_MADE),
        ):
            with self.subTest(fault=fault):
                result = replace(expected, schedule=fixed)
                self.assertEqual(faults([source], plan, [result]), (Fault(source.number, fault),))
