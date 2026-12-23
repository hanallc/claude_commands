"""Tests for the save of a sequenced plan. The case numbers are those of List 1103, rule 12."""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.direct import plan_sequence, plan_tool
from scripts.lib import atomic_file
from scripts.list_stop import admission
from scripts.production import list_records, list_settings, plan_document, staff, the_list, unit_queue_map
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, isolated_staff_file

FIRST = '''# Plan

### Item — Show the queue
**After:** none

```markdown
### Item 99 — An example, not a line
**After:** item 98
```

### Item — Move the owners
**After:** "Show the queue"

## Notes
'''


class PlanToolTests(unittest.TestCase):
    keeper: staff.StaffId = staff.StaffId("")
    plan: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment: dict[str, str] = {}
        _ = self.enterContext(isolated_staff_file(root / "staff.json", environment))
        self.enterContext(patch.dict(os.environ, environment))
        self.keeper = fixture_list_producer().id
        admission.prepare()
        self.plan = root / "plan.md"

    def save(self, text: str) -> str:
        _ = self.plan.write_text(text, encoding="utf-8")
        _ = plan_tool.save(self.plan)
        return self.plan.read_text(encoding="utf-8")

    def test_a_new_line_gets_its_number_in_the_save(self) -> None:
        # Case 1. A line can name another new line by its title.
        saved = self.save(FIRST)
        self.assertEqual(saved, FIRST.replace("Item — Show", "Item 1 — Show").replace("Item — Move", "Item 2 — Move")
                         .replace('"Show the queue"', "item 1"))
        self.assertFalse(list_records.item_store(self.keeper).path("L1").exists())
        for text in (saved, "# Plan\n"):
            with self.subTest(text=text):
                _ = self.plan.write_text(text)
                before = self.plan.stat().st_ino
                _ = plan_tool.save(self.plan)
                self.assertEqual(self.plan.read_text(), text)
                self.assertEqual(self.plan.stat().st_ino, before)

    def test_save_links_the_numbered_document_to_the_plan(self) -> None:
        owner = fixture_member("showrunner", name="owner").id
        store = list_records.item_store(self.keeper)
        with admission.operation():
            list_settings.write_model(store.folder(), list_settings.Model.NEW)
            for run, retry in (("current", False), ("", False), ("current", True)):
                with self.subTest(run=run, retry=retry):
                    plan = the_list.add(self.keeper, "Move the queue", owner=owner, source="nate",
                                        changes={"item_type": list_records.ItemType.PLAN})
                    started = the_list.take_design(self.keeper, plan.id, owner, "current")
                    _ = self.plan.write_text(FIRST)
                    args = ["save", "--plan", str(self.plan), "--item", plan.id]
                    if run:
                        args.extend(["--run", run])
                    numbers = (plan.number + 1, plan.number + 2)
                    if retry:
                        record = store.path(plan.id)
                        missing = record.rename(self.plan.parent / "missing.md")
                        errors = io.StringIO()
                        try:
                            with contextlib.redirect_stderr(errors):
                                self.assertEqual(plan_tool.main(args), 1)
                        finally:
                            _ = missing.rename(record)
                        self.assertIn(plan.id, errors.getvalue())
                        self.assertEqual(plan_sequence.read(self.plan.read_text()).numbers, numbers)

                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(plan_tool.main(args), 0)
                    self.assertEqual(plan_sequence.read(self.plan.read_text()).numbers, numbers)
                    saved = list_records.load(self.keeper, plan.id)
                    self.assertEqual(plan_document.document(saved), self.plan)
                    self.assertEqual(saved.design, list_records.DesignReady() if run else started.design)
                    ready = " — design ready" if run else ""
                    self.assertEqual(output.getvalue().splitlines()[-1], f"{plan.id} — {self.plan}{ready}")
                    if retry:
                        self.assertEqual(the_list.reserve_numbers(self.keeper, 1)[0].number, numbers[-1] + 1)

    def test_an_edit_keeps_each_number(self) -> None:
        # Cases 2, 3 and 8 cover edits, insertions and removals.
        saved = self.save(FIRST)
        between = "### Item — Test the move\n**After:** item 1\n\n### Item 2 — Move each owner"
        saved = self.save(saved.replace("### Item 2 — Move the owners", between))
        self.assertEqual([(line.number, line.title) for line in plan_sequence.read(saved).lines],
                         [(1, "Show the queue"), (3, "Test the move"), (2, "Move each owner")])
        saved = self.save(saved.replace("### Item 3 — Test the move\n**After:** item 1\n", ""))
        self.assertIn("### Item 4 — Later", self.save(saved + "\n### Item — Later\n**After:** item 2\n"))

    def test_an_item_that_exists_keeps_its_number(self) -> None:
        # Case 4, and the conversion of a container (rule 14).
        owner = fixture_member("showrunner", name="owner").id
        made = the_list.add(self.keeper, "Show the queue", owner=owner, source="nate", changes={})
        saved = self.save(FIRST.replace("Item — Show", "Item 1 — Show"))
        self.assertEqual(plan_sequence.read(saved).numbers, (1, 2))
        self.assertEqual(list_records.load(self.keeper, made.id), made)

    def test_the_reader_names_the_lines_that_an_approval_leaves(self) -> None:
        # Cases 9 and 10 cover edits before the save.
        plan = plan_sequence.read(FIRST.replace("Item — Show", "Item 1 — Show") + "### Item 1 — Again\n**After:** none\n")
        self.assertEqual([line.title for line in plan.without_number], ["Move the owners"])
        self.assertEqual(plan.repeated_numbers, (1,))

    def test_a_stop_before_the_write_leaves_a_number_unused(self) -> None:
        # Case 11.
        with patch.object(atomic_file, "write_text_atomic", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            _ = self.save(FIRST)
        self.assertEqual(self.plan.read_text(), FIRST)
        self.assertEqual(plan_sequence.read(self.save(FIRST)).numbers, (3, 4))

    def test_save_reports_problems_and_keeps_the_text(self) -> None:
        text = ('### Item 50 — First\n**After:** item 51\n'
                '### Item 51 — Second\n**After:**   "Missing"\n'
                '### Item 50 — Again\n**After:** none\n'
                '### Item — Broken\n**After:** the queue\n'
                '### Item — Missing field\n'
                '### Item 7: Later\n**After:** none\n'
                '### Item — New\n**After:** none\n')
        _ = self.plan.write_text(text)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(plan_tool.main(["save", "--plan", str(self.plan)]), 0)
        self.assertEqual(self.plan.read_text(), text.replace("Item — New", "Item 1 — New"))
        messages = output.getvalue().splitlines()[5:]
        for title, reason in (("First", "comes before the work"), ("Second", "0 lines have that title"),
                              ("Again", "More than one line has item 50"), ("Broken", "separate"),
                              ("Missing field", "Write one line"), ("Later", "Write"),
                              ("First", "normal before approval"), ("New", "normal before approval")):
            with self.subTest(title=title, reason=reason):
                self.assertEqual(sum(title in line and reason in line for line in messages), 1)

        broken = "### Item 2 — Broken\n"
        self.assertEqual(self.save(broken + "### Item — Next\n**After:** none\n"),
                         broken + "### Item 3 — Next\n**After:** none\n")

    def test_save_reuses_reservations_when_the_document_changes(self) -> None:
        reserve = the_list.reserve_numbers
        edits = iter((FIRST + "### Item — More\n**After:** none\n", FIRST.replace("Move the owners", "Move now")))

        def edit(keeper: staff.StaffId, count: int) -> tuple[the_list.ReservedNumber, ...]:
            numbers = reserve(keeper, count)
            _ = self.plan.write_text(next(edits))
            return numbers

        with patch.object(the_list, "reserve_numbers", edit):
            saved = self.save(FIRST)
        self.assertEqual([(line.number, line.title) for line in plan_sequence.read(saved).lines],
                         [(1, "Show the queue"), (2, "Move now")])
        self.assertEqual(plan_sequence.read(self.save(saved + "### Item — Later\n**After:** none\n")).numbers,
                         (1, 2, 4))

    def test_show_prints_the_revision_and_the_lines(self) -> None:
        saved = self.save(FIRST.replace("**After:** none", "**Owner:** sleepy\n**After:** none"))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(plan_tool.main(["show", "--plan", str(self.plan)]), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            f"revision {plan_sequence.read(saved).revision}", "item 1 — Show the queue (owner sleepy)",
            "item 2 — Move the owners (no owner) (after item 1)"])

    def test_an_owner_writes_sequenced_plans_after_its_move(self) -> None:
        unit = fixture_member("unit", name="messaging", parent=fixture_member("showrunner", name="owner").id)
        output = io.StringIO()
        with patch.dict(os.environ, {"UNIT_QUEUE_STATE_DIR": str(self.plan.parent), "CODEX_THREAD_ID": "",
                                     "CLAUDE_CODE_SESSION_ID": unit.current_session}), contextlib.redirect_stdout(output):
            _ = plan_tool.main(["format"])
            unit_queue_map.save(unit.id, ())
            _ = plan_tool.main(["format"])
            with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "unknown"}):
                _ = plan_tool.main(["format"])
        self.assertEqual(output.getvalue().split(), ["phased", "sequenced", "phased"])


if __name__ == "__main__":
    _ = unittest.main()
