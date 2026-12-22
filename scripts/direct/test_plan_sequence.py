"""Check how the plan reader handles owners and dependencies."""

from __future__ import annotations

import hashlib
import unittest

from scripts.direct.plan_sequence import LineTitle, PlanLine, order_problems, read


class PlanSequenceTests(unittest.TestCase):
    def test_owner(self) -> None:
        for entry, expected in (
            ("**Owner:**   NewStaff  \n", "NewStaff"),
            ("", None),
            ("**Owner:** none\n", None),
            ("**Owner:** None\n", None),
            ("```md\n**Owner:** sleepy\n```\n", None),
        ):
            with self.subTest(entry=entry):
                plan = read(f"### Item 12 — Draft\n{entry}**After:** none\n")
                line, = plan.lines
                self.assertEqual(line.owner, expected)

    def test_numbers_and_after(self) -> None:
        first = "### Item 12 — Draft\n**After:** none\n"
        body = "\n**Owner:**  sleepy  \n**After:** item 12\n"
        text = (first + "### Item — Review" + body
                + '### Item 14 — Publish\n**After:** item 12, "Review"\n')
        plan = read(text)

        self.assertEqual(plan.revision, hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(plan.numbers, (12, 14))
        self.assertEqual(plan.without_number, (
            PlanLine(number=None, title="Review", after=(12,), owner="sleepy", body=body),
        ))
        self.assertEqual(plan.lines[0].after, ())
        self.assertEqual(plan.lines[2].after, (12, LineTitle("Review")))
        self.assertEqual(order_problems(plan), ())
        self.assertEqual(plan.with_numbers((13,)), first + "### Item 13 — Review" + body
                         + "### Item 14 — Publish\n**After:** item 12, item 13\n")

        for separator in (",", " , "):
            with self.subTest(separator=separator):
                plan = read(f'### Item 20 — Publish\n**After:** "Draft, revised"{separator}item 19\n')
                line, = plan.lines
                self.assertEqual((line.number, line.after), (20, (LineTitle("Draft, revised"), 19)))

        reviews = ('### Item — Draft\n**After:** none\n'
                   '### Item — Review\n**After:** "Draft"\n'
                   '### Item — Review\n**After:**   "Missing"\n')
        self.assertEqual(read(reviews).with_numbers((1, 2, 3)),
                         '### Item 1 — Draft\n**After:** none\n'
                         + '### Item 2 — Review\n**After:** item 1\n'
                         + '### Item 3 — Review\n**After:**   "Missing"\n')

    def test_repeated_numbers(self) -> None:
        plan = read("### Item 12 — Draft\n**After:** none\n"
                    + "### Item 12 — Review\n**After:** none\n")
        self.assertEqual(plan.repeated_numbers, (12,))
        problem, = order_problems(plan)
        self.assertIn("12", problem.reason)

    def test_unread_lines_keep_their_text_and_position(self) -> None:
        first = "### Item 12 — Draft\n**After:** none\n"
        owners = "### Item — Edit\n**Owner:** sleepy\n**After:** item 12\n**Owner:** simone\n"
        missing = "### Item — Review\nCheck the draft.\n"
        plan = read(first + owners + missing + '### Item — Publish\n**After:** "Edit"\n')

        self.assertEqual([line.title for line in plan.lines], ["Draft", "Publish"])
        self.assertEqual([line.text for line in plan.unread_lines], [owners, missing])
        for line, field in zip(plan.unread_lines, ("owner", "after"), strict=True):
            with self.subTest(field=field):
                self.assertIn(field, line.reason.lower())
        self.assertEqual(plan.with_numbers((13,)), first + owners + missing
                         + '### Item 13 — Publish\n**After:** "Edit"\n')

        malformed = read("### Item 7: Later\n### Item 8 — Missing field\n")
        self.assertEqual([line.number for line in malformed.unread_lines], [7, 8])

        notes = "### Items to check\n### Itemized costs\n"
        for bad in (
            '### Item — Edit\n**After:** "First""Last"\n',
            '### Item — Edit\n**After:** "Draft",,item 19\n',
            "### Item13 — Edit\n**After:** none\n",
            " ### Item 13 — Edit\n**After:** none\n",
            "  ### Item 13 — Edit\n**After:** none\n",
            "   ### Item 13 — Edit\n**After:** none\n",
        ):
            with self.subTest(bad=bad):
                text = first + bad + notes
                plan = read(text)
                self.assertEqual(plan.numbers, (12,))
                self.assertEqual([line.text for line in plan.unread_lines], [bad])
                self.assertEqual(plan.with_numbers(()), text)

    def test_order_problems_include_all_dependencies(self) -> None:
        drafts = "### Item 1 — Draft\n**After:** none\n### Item 2 — Draft\n**After:** none\n"
        review = '### Item 3 — Review\n**After:** "Draft", "Outline"\n'
        for reference in ("item 5", '"Edit"'):
            with self.subTest(reference=reference):
                publish = f"### Item 4 — Publish\n**After:** {reference}\n"
                edit = "### Item 5 — Edit\n**After:** none\n"
                text = drafts + review + publish + edit
                problems = order_problems(read(text))
                self.assertCountEqual([problem.title for problem in problems], ["Review", "Review", "Publish"])
                reasons = [problem.reason for problem in problems if problem.title == "Review"]
                for title in ("Draft", "Outline"):
                    self.assertTrue(any(title in reason for reason in reasons), reasons)

        plan = read(drafts + review)
        self.assertEqual(plan.with_numbers(()), drafts + review)


if __name__ == "__main__":
    _ = unittest.main()
