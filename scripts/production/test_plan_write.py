"""Exercise the plan writer with a saved job and real plan files."""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import cast

from scripts.astra import astra_work
from scripts.production import plan_write


class PlanWriteTests(unittest.TestCase):
    def test_codex_approves_plan_tools(self) -> None:
        self.assertIn('default_tools_approval_mode="approve"', plan_write.codex_config(Path("job")))

    def test_only_an_active_designer_can_write_listed_plans(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folder = root / "job"
        plan = root / "plan.md"
        new = root / "new.md"
        other = root / "other.md"
        link = root / "link.md"
        linked_parent = root / "link"
        hard_link = root / "hard.md"
        _ = plan.write_text("Start\r\nrepeat repeat\r\n")
        plan.chmod(0o640)
        _ = other.write_text("Keep this.")
        link.symlink_to(other)
        linked_parent.symlink_to(root, target_is_directory=True)
        hard_link.hardlink_to(other)
        paths = (plan, new, link, linked_parent / other.name, hard_link)
        brief = astra_work.DocumentBrief("caller", "request", "designer", "", str(root),
                                        "Edit the plan.", (), tuple(map(str, paths)))
        job = astra_work.reserve_document_job(folder, brief, astra_work.JobProfile("codex", "fixture", "high", "", "codex1"))
        for path, old, expected in (
            (plan, "Start", "Wrote 23 bytes."),
            (plan, "missing", "no match"),
            (plan, "repeat", "more than one match"),
            (plan, "", "empty"),
            (new, None, "Wrote 4 bytes."),
            (other, None, "saved plan list"),
            (link, None, "symbolic links"),
            (linked_parent / other.name, None, "symbolic links"),
            (hard_link, None, "one link"),
            (plan, None, "finished"),
        ):
            with self.subTest(path=path, old=old):
                if path == plan and old is None:
                    outcome = astra_work.DocumentJobOutcome("completed", "Done", "notice")
                    astra_work.write_document_job(folder, replace(job, outcome=outcome))
                arguments = {"text": "Plan"} if old is None else {"old_text": old, "new_text": "Début"}
                params = {"name": "write_plan" if old is None else "edit_plan",
                          "arguments": {"path": str(path), **arguments}}
                reply = plan_write.answer(folder, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
                assert reply is not None
                result = cast(dict[str, object], reply["result"])
                message = cast(list[dict[str, str]], result["content"])[0]["text"]
                self.assertIn(expected, message)
                if expected.startswith("Wrote"):
                    self.assertFalse(result["isError"])
                else:
                    self.assertTrue(result["isError"])
                    self.assertIn(str(path), message)
                self.assertEqual(plan.read_bytes(), "Début\r\nrepeat repeat\r\n".encode())
                self.assertEqual(plan.stat().st_mode & 0o777, 0o640)
                self.assertEqual(other.read_text(), "Keep this.")
        self.assertEqual(new.read_text(), "Plan")
