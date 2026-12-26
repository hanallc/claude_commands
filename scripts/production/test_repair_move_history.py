"""Check the repair of the owner move history in private List files."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.production import repair_move_history


class MoveHistoryTests(unittest.TestCase):
    def test_repair_preserves_other_lines_and_repeats_safely(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, USER_ZONE="Asia/Bangkok"))
        recipient = "a0882376-677b-4da5-adbb-f11db9146021"
        first = "2026-12-26T08:40:09.603209+00:00"
        last = "2026-12-26T08:40:50.895426+00:00"

        def line(moment: str, source: str, **fields: object) -> str:
            return "- " + json.dumps({"time": moment, "source": source, **fields}, ensure_ascii=False) + "\r\n"

        def run(*, write: bool) -> str:
            with redirect_stdout(io.StringIO()) as output:
                repair_move_history.repair(folder, write=write)
            return output.getvalue()

        words = "The owner move changed L1103 to a Plan. You no longer own this item."
        notice: dict[str, object] = {"request": "owner-move-plan-624d3f7d", "action": "action-words", "words": words}
        pending: dict[str, object] = {**notice, "form_words": words, "state": "pending", "alerted_to": "",
                                      "recipient": recipient, "origin": "Studio", "carries_action_words": True}
        waiting = line(first, "nate via Studio", feedback=pending)
        sent = line(last, "nate via Studio", feedback=dict(pending, state="sent", confirmed_recipients=[recipient]))
        note = 'nate answered the check of the plan of sleepy at 2026-12-25T11:54:00+07:00: "Yes. I approve."'
        answer = line("2026-12-26T08:40:09.951905+00:00", "Owner move", note=note)
        fixed = answer.replace("at 2026-12-25T11:54:00+07:00", "on Dec 25 11:54 +07")
        result = line(first, "Owner move", feedback=dict(notice, state="sent", alerted_to="", recipient=recipient,
                                                        confirmed_recipients=[recipient], origin="Owner move"))
        prefix = "## Description\r\n" + waiting + "\n## Log\r\n"
        other = line(last, "nate via Studio", feedback=dict(pending, request="turn-into-6288"))
        plan = folder / "L1103.md"
        single = folder / "L65.md"
        untouched = folder / "L12.md"
        original = (prefix + waiting + answer + sent + other).encode()
        _ = plan.write_bytes(original)
        _ = single.write_bytes((prefix + waiting).replace("L1103", "L65").encode())
        _ = untouched.write_bytes((prefix + other).encode())
        preview = run(write=False)
        self.assertEqual(plan.read_bytes(), original)
        for text in ("L1103", "L65", waiting, answer, sent, fixed, result, "After (removed)"):
            self.assertIn(text.rstrip(), preview)
        self.assertEqual(run(write=True), preview)
        expected = (prefix + result + fixed + other).encode()
        self.assertEqual(plan.read_bytes(), expected)
        lone = line(first, "Owner move", feedback=dict(notice, state="pending", alerted_to="", recipient=recipient,
                                                      origin="Owner move"))
        self.assertEqual(single.read_bytes(), (prefix + lone).replace("L1103", "L65").encode())
        self.assertEqual(untouched.read_bytes(), (prefix + other).encode())
        self.assertEqual(run(write=True), "No records need repair.\n")
        self.assertEqual(plan.read_bytes(), expected)
