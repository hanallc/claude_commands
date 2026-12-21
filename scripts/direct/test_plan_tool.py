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
from scripts.direct.plan_sequence import PlanError
from scripts.lib import atomic_file
from scripts.production import list_records, staff, the_list, unit_queue_map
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
        self.plan = root / "plan.md"

    def save(self, text: str) -> str:
        """Save over the present revision and return the document."""
        _ = plan_tool.save(self.plan, text, plan_tool.revision(plan_tool.current(self.plan)))
        return self.plan.read_text()

    def refused(self, text: str) -> str:
        before = self.plan.read_text() if self.plan.exists() else None
        with self.assertRaises(PlanError) as refusal:
            _ = self.save(text)
        self.assertEqual(self.plan.read_text() if self.plan.exists() else None, before)
        return str(refusal.exception)

    def test_a_new_line_gets_its_number_in_the_save(self) -> None:
        # Case 1. A line can name another new line by its title.
        saved = self.save(FIRST)
        self.assertEqual(saved, FIRST.replace("Item — Show", "Item 1 — Show").replace("Item — Move", "Item 2 — Move")
                         .replace('"Show the queue"', "item 1"))
        self.assertFalse(list_records.item_store(self.keeper).path("L1").exists())
        self.assertEqual(self.save(saved), saved)

    def test_an_edit_keeps_each_number(self) -> None:
        # Cases 2, 3 and 8: a changed title, a line between two lines, and a removed line.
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
        # Cases 9 and 10: an edit outside the plan tool.
        plan = plan_sequence.read(FIRST.replace("Item — Show", "Item 1 — Show") + "### Item 1 — Again\n**After:** none\n")
        self.assertEqual([line.title for line in plan.without_number], ["Move the owners"])
        self.assertEqual(plan.repeated_numbers, (1,))

    def test_a_stop_before_the_write_leaves_a_number_unused(self) -> None:
        # Case 11.
        with patch.object(atomic_file, "write_text_atomic", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            _ = self.save(FIRST)
        self.assertFalse(self.plan.exists())
        self.assertEqual(plan_sequence.read(self.save(FIRST)).numbers, (3, 4))

    def test_a_save_refuses_a_plan_that_it_cannot_order(self) -> None:
        saved = self.save(FIRST)
        line = "\n### Item {} — Later\n**After:** {}\n"
        for added, words in ((line.format(50, "none"), "item 50 does not exist"),
                             (line.format(1, "none"), "more than one line has item 1"),
                             ("\n### Item — Later\n**After:** \"No line\"\n", "0 lines have that title"),
                             ("\n### Item — Later\n**After:** the queue\n", 'After takes "none"'),
                             ("\n### Item — Later\n", 'write one line "**After:**'),
                             ("\n### Item 7: Later\n**After:** none\n", 'write "### Item — <title>"')):
            with self.subTest(words=words):
                self.assertIn(words, self.refused(saved + added))
        self.assertIn("comes before the work", self.refused(saved.replace("**After:** none", "**After:** item 2", 1)))
        self.assertIn("has no line", self.refused("# Plan\n"))

    def test_a_save_refuses_an_old_revision(self) -> None:
        saved = self.save(FIRST)
        base = plan_sequence.read(saved).revision
        other = self.save(saved + "\nMore notes.\n")
        draft = self.plan.with_name("draft.md")
        _ = draft.write_text(saved + "\nMy notes.\n")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(plan_tool.main(["save", "--plan", str(self.plan), "--from", str(draft), "--revision", base]), 1)
        self.assertIn("changed after you read it", errors.getvalue())
        self.assertEqual(self.plan.read_text(), other)

    def test_show_prints_the_revision_and_the_lines(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _ = plan_tool.main(["show", "--plan", str(self.plan)])
            saved = self.save(FIRST)
            _ = plan_tool.main(["show", "--plan", str(self.plan)])
        self.assertEqual(output.getvalue().splitlines(), [
            "revision none", f"revision {plan_sequence.read(saved).revision}", "item 1 — Show the queue",
            "item 2 — Move the owners (after item 1)"])

    def test_an_owner_writes_sequenced_plans_after_its_move(self) -> None:
        unit = fixture_member("unit", name="messaging", parent=fixture_member("showrunner", name="owner").id)
        output = io.StringIO()
        with patch.dict(os.environ, {"UNIT_QUEUE_STATE_DIR": str(self.plan.parent), "CODEX_THREAD_ID": "",
                                     "CLAUDE_CODE_SESSION_ID": unit.current_session}), contextlib.redirect_stdout(output):
            _ = plan_tool.main(["format"])
            unit_queue_map.save(unit.id, ())
            _ = plan_tool.main(["format"])
        self.assertEqual(output.getvalue().split(), ["phased", "sequenced"])


if __name__ == "__main__":
    _ = unittest.main()
