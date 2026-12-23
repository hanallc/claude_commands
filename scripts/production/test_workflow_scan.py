"""Check workflow findings on List items and saved records."""
from __future__ import annotations

import os
import re
import signal
import tempfile
import time
import unittest
from dataclasses import replace
from types import FrameType
from unittest.mock import patch

from scripts.lib import conf
from scripts.production import list_records, list_settings, test_the_list, the_list, workflow
from scripts.production.list_records import ItemChange, ItemMark, ItemState, ItemType, NoItemType
from scripts.production.test_step_events import FIRST, WORKING, WRITING
from scripts.production.test_workflow import repository_text, with_words
from scripts.production.workflow_scan import Finding, FindingKind, findings, scan


def wrapped_timeout() -> list_records.ListError:
    error = list_records.ListError("The record store wraps a file error.")
    error.__context__ = TimeoutError("caller")
    return error


def caller_alarm(signum: int, frame: FrameType | None) -> None:
    del signum, frame
    raise TimeoutError("caller")


def slow_load(keeper: str, identity: str) -> None:
    del keeper, identity
    time.sleep(5)


class WorkflowScanTests(unittest.TestCase):
    def test_findings(self) -> None:
        text = re.sub(r"(?m)^marks\.paused\..*$", "", repository_text())
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
            _ = conf.path("workflow").write_text(text, encoding="utf-8")
            rules = workflow.read_rules()
        writing = replace(WORKING, log=(ItemChange(FIRST, WRITING, "morty"),))
        untyped = replace(WORKING, item_type=NoItemType.ABSENT)
        for item, expected in (
            (untyped, (Finding(1, FindingKind.NO_TYPE, "no_type/none/none"),)),
            (replace(untyped, title="Bug: the page is slow"), (Finding(1, FindingKind.NO_TYPE, "no_type/none/none"),)),
            (replace(untyped, state=ItemState.CLOSED), ()),
            (replace(WORKING, state=ItemState.SCHEDULED), (Finding(1, FindingKind.STATE, "state/code/scheduled"),)),
            (replace(WORKING, item_type=ItemType.ENHANCEMENT),
             (Finding(1, FindingKind.STEP_MISSING, "step_missing/code/none"),)),
            (replace(writing, item_type=ItemType.FEATURE), ()),
            (replace(writing, item_type=ItemType.INVESTIGATION),
             (Finding(1, FindingKind.STEP, "step/study/writing"),)),
            (replace(WORKING, item_type=ItemType.PROPOSAL, state=ItemState.NEW), ()),
            (replace(WORKING, item_type=ItemType.QUESTION, state=ItemState.ANSWERED), ()),
            (replace(writing, item_type=ItemType.TASK), ()),
            (replace(writing, item_type=ItemType.SCHEDULED),
             (Finding(1, FindingKind.STEP, "step/task/writing"),)),
            (replace(WORKING, item_type=ItemType.SCHEDULED, state=ItemState.SCHEDULED), ()),
            (replace(WORKING, item_type=ItemType.QUESTION), ()),
            (replace(WORKING, item_type=ItemType.PLAN, state=ItemState.NEW,
                     marks=frozenset({ItemMark.PAUSED, ItemMark.NEEDS_ME})),
             (Finding(1, FindingKind.MARK, "mark/plan/paused"),)),
        ):
            with self.subTest(kind=item.item_type, state=item.state):
                self.assertEqual(findings((item,), rules), expected)

    def test_shown_words_do_not_change_causes(self) -> None:
        task = replace(WORKING, item_type=ItemType.TASK, state=ItemState.NEW)
        items = (task, replace(task, number=2, title="Read the report"))
        text = repository_text()
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
            path = conf.path("workflow")
            _ = path.write_text(text, encoding="utf-8")
            before = findings(items, workflow.read_rules())
            changed = with_words(text, {"states.new": "Fresh", "types.task": "Job", "workflow.task": "Action"})
            _ = path.write_text(changed, encoding="utf-8")
            after = findings(items, workflow.read_rules())
        self.assertEqual(before, (Finding(1, FindingKind.STATE, "state/task/new"),
                                  Finding(2, FindingKind.STATE, "state/task/new")))
        self.assertEqual(after, before)

    def test_scan_continues_after_damage(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        keeper = test_the_list.MORTY.id
        store = list_records.item_store(keeper)
        _ = fixture.list_config.with_name("workflow.conf").write_text(repository_text(), encoding="utf-8")
        list_settings.write_model(store.folder(), list_settings.Model.OLD)
        first = fixture.add("First", changes={"item_type": ItemType.TASK})
        damaged = fixture.add("Second")
        question = fixture.add("Third", changes={"item_type": ItemType.QUESTION})
        last = fixture.add("Fourth", changes={"item_type": ItemType.TASK})
        closed = the_list.close(keeper, fixture.add("Fifth").id, "Complete.", source="runner")
        for item in (damaged, closed):
            fields, body = store.read(item.id)
            store.write(item.id, {**fields, "marks": '["Unknown"]'}, body)
        header, body = store.text(question.id).split("\n---\n", 1)
        _ = store.path(question.id).write_text(
            header + '\nquestion_registration: "null"\nrecord_type: question\n---\n' + body, encoding="utf-8")
        before = {path: path.read_bytes() for path in store.folder().iterdir() if path.is_file()}
        expected = (
            Finding(first.number, FindingKind.STATE, "state/task/new"),
            Finding(damaged.number, FindingKind.UNREADABLE, "unreadable/ListError"),
            Finding(question.number, FindingKind.UNREADABLE, "unreadable/TypeError"),
            Finding(last.number, FindingKind.STATE, "state/task/new"),
            Finding(closed.number, FindingKind.UNREADABLE, "unreadable/ListError"),
        )
        self.assertEqual(scan(keeper), expected)
        paths = sorted(store.folder().glob("L*.md"))
        paths.insert(1, store.path("L99999"))
        with patch("scripts.production.workflow_scan.source_paths", return_value=paths):
            self.assertEqual(scan(keeper), expected)
        for fault in (TimeoutError("caller"), wrapped_timeout()):
            with patch.object(list_records, "load", side_effect=fault), self.assertRaisesRegex(TimeoutError, "caller"):
                _ = scan(keeper)
        alarm = signal.signal(signal.SIGALRM, caller_alarm)
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, 0.2)
            with (patch.object(list_records, "load", side_effect=slow_load),
                  self.assertRaisesRegex(TimeoutError, "caller")):
                _ = scan(keeper)
            self.assertIs(signal.getsignal(signal.SIGALRM), caller_alarm)
        finally:
            _ = signal.setitimer(signal.ITIMER_REAL, 0)
            _ = signal.signal(signal.SIGALRM, alarm)
        with patch.object(list_records, "load", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _ = scan(keeper)
        self.assertEqual({path: path.read_bytes() for path in store.folder().iterdir() if path.is_file()}, before)
