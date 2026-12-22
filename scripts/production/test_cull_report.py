"""Check the reports against private List items and plan files."""
from __future__ import annotations

import os
import re
import subprocess
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.production import cull_report, list_records, list_settings, staff, the_list
from scripts.production.list_records import ItemState, ItemType, Tag
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OTHER, OWNER


class CullReportTests(ListPageFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        list_settings.write_routes(list_records.folder(MORTY.id),
                                   {family: list_settings.Route.MOVED for family in list_settings.Family})

    def snapshot(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in (self.root / "state").rglob("*") if path.is_file()}

    def report(self, command: str, *options: str) -> str:
        output = self.root / "report.md"
        before = self.snapshot()
        self.assertEqual(cull_report.main([command, "--out", str(output), *options]), 0)
        self.assertEqual(self.snapshot(), before)
        return output.read_text()

    def test_cull_and_decisions(self) -> None:
        tag = (Tag("efficiency"),)
        for title, kind, tags, requester in (
                ("Fix A | B", ItemType.PROPOSAL, tag, OWNER.id),
                ("Keep private", ItemType.PROPOSAL, tag, list_records.RequestedBy.NATE),
                ("Reduce the wait", ItemType.TASK, tag, OWNER.id),
                ("Other work", ItemType.TASK, (Tag("efficiency2"),), OWNER.id),
                ("Old proposal", ItemType.PROPOSAL, (), OTHER.id)):
            _ = the_list.add(MORTY.id, title, owner=OWNER.id, requested_by=requester, source="morty",
                             changes={"item_type": kind, "tags": tags})
        _ = the_list.close(MORTY.id, "L5", "Complete.", source="morty")
        for source in (*cull_report.MOVE_SOURCES, "moved from Review"):
            _ = the_list.add(MORTY.id, f"From {source}", owner=OWNER.id, requested_by=list_records.RequestedBy.NATE,
                             source=source, changes={"item_type": ItemType.PROPOSAL})
        folder = self.root / "plans"
        folder.mkdir()
        plan = folder / "builder-next.md"
        _ = plan.write_text("- [x] Done\n- [ ] Read the notes\n  - [ ] Nested\n")
        saved = (NOW - timedelta(days=3, hours=23)).timestamp()
        os.utime(plan, (saved, saved))
        asked = self.root / "asked.txt"
        _ = asked.write_text("L8 You asked for a proposal.\n")
        words = self.root / "words.txt"
        _ = words.write_text("L7 A | B.\n")
        original = self.report("cull", "--next", str(folder), "--asked", str(asked), "--words", str(words))
        self.assertIn("Dec 5: 216. Now: 5.", original)
        self.assertIn("Dec 5: 165. Now: 3.", original)
        self.assertIn("Dec 5: 108. Now: 1.", original)
        self.assertIn("both groups: 2", original)
        self.assertIn("excludes: 2", original)
        self.assertIn("| L1 | Fix A &#124; B | sdlc | sdlc | 0 |  |  |", original)
        self.assertIn("| L3 | Reduce the wait", original)
        self.assertIn("| L6 | From moved from Review | requester not known |", original)
        self.assertIn("| L7 | From efficiency ledger | requester not known. Words of nate: A &#124; B. | sdlc | 0 |  |  |", original)
        self.assertIn("builder-next.md:2 | Read the notes | requester not known | builder | 3 |  |  |", original)
        self.assertIn("- L8, From moved from Review: You asked for a proposal.", original)
        self.assertNotIn("| L8 |", original)
        for title in ("Keep private", "Other work", "Old proposal", "Nested"):
            self.assertNotIn(title, original)
        rows = [line for line in original.splitlines() if line.endswith("|  |  |")]
        self.assertEqual(len(rows), 5)
        complete = original.replace("|  |  |", "| keep as a Proposal | Still needed. |", 1)
        complete = complete.replace("|  |  |", "| close | Complete. |")
        output = self.root / "report.md"
        for text, failures in (
                (original, ("L1: missing answer", "L3: missing reason", "builder-next.md:2: missing answer")),
                (complete, ()),
                (re.sub(r"\| ---:? \|", "| ------ |", complete.replace("| Source |", "| Source    |")), ()),
                (complete.replace("| close | Complete.", "| later | "), ("L3: invalid answer", "L3: missing reason")),
                ("\n".join(line for line in complete.splitlines() if not line.startswith("| L1 |")),
                 ("expected 3 rows", "missing row L1"))):
            with self.subTest(failures=failures), redirect_stderr(StringIO()) as errors:
                _ = output.write_text(text)
                self.assertEqual(cull_report.main(["check", str(output)]), int(bool(failures)), errors.getvalue())
                for failure in failures:
                    self.assertIn(failure, errors.getvalue())

    def test_next_uses_each_line_date_and_each_folder(self) -> None:
        repo = self.root / "tracked"
        repo.mkdir()
        environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "init", "-q"], cwd=repo, env=environment, check=True)
        plan = repo / "unit-next.md"
        for days, task in ((12, "First\u2028part"), (2, "Second")):
            with plan.open("a") as stream:
                _ = stream.write(f"- [ ] {task}\n")
            environment["GIT_AUTHOR_DATE"] = (NOW - timedelta(days=days)).isoformat()
            _ = commit_repository(repo, task, env=environment)
        other = self.root / "other"
        other.mkdir()
        _ = (other / "unit-next.md").write_text("- [ ] Third\n")
        report = self.report("cull", "--next", str(repo), "--next", str(other))
        self.assertIn("unit-next.md:1 | First part | requester not known | unit | 12 |", report)
        self.assertIn("unit-next.md:2 | Second | requester not known | unit | 2 |", report)
        self.assertIn("other/unit-next.md:1 | Third |", report)

    def test_new_groups_only_new_work(self) -> None:
        for title, owner, kind, state in (
                ("Write the plan", OWNER.id, ItemType.TASK, ItemState.NEW),
                ("Check the report", OTHER.id, ItemType.PROPOSAL, ItemState.NEW),
                ("Fix the label", OWNER.id, ItemType.BUG, ItemState.NEW),
                ("Is it ready?", OWNER.id, ItemType.QUESTION, ItemState.NEW),
                ("Work began", OTHER.id, ItemType.TASK, ItemState.WORKING)):
            _ = self.add(title, state, owner=owner, item_type=kind)
        report = self.report("new")
        self.assertIn("Nov 16, 2026, 13:00 EST", report)
        self.assertIn("Total: 3", report)
        builds, sdlc = report.split("## sdlc (2)")
        self.assertIn("## builds (1)", builds)
        self.assertIn("| L2 | Check the report | Proposal | builds | 0 |", builds)
        self.assertIn("| L1 | Write the plan | Task | sdlc | 0 |", sdlc)
        self.assertIn("| L3 | Fix the label | Bug | sdlc | 0 |", sdlc)
        self.assertNotIn("Is it ready?", report)
        self.assertNotIn("Work began", report)
        with patch.object(cull_report, "owner_name", return_value="sdlc"):
            report = self.report("new")
        self.assertEqual([line for line in report.splitlines() if line.startswith("## ")], ["## sdlc (2)", "## sdlc (1)"])

    def test_bad_record_preserves_the_last_report(self) -> None:
        _ = self.add("Readable", ItemState.NEW)
        _ = (list_records.folder(MORTY.id) / "L2.md").write_text("Unreadable")
        output = self.root / "report.md"
        _ = output.write_text("Previous report")
        for args in (["new"], ["cull", "--next", str(self.root)]):
            with self.subTest(args=args), redirect_stderr(StringIO()) as errors:
                self.assertEqual(cull_report.main([*args, "--out", str(output)]), 1)
                self.assertIn("L2", errors.getvalue())
                self.assertEqual(output.read_text(), "Previous report")
        (list_records.folder(MORTY.id) / "L2.md").unlink()
        partial = replace(staff.snapshot(), completeness=staff.StaffCompleteness.INCOMPLETE)
        with patch.object(staff, "snapshot", return_value=partial), redirect_stderr(StringIO()):
            self.assertEqual(cull_report.main(["new", "--out", str(output)]), 1)
        self.assertEqual(output.read_text(), "Previous report")
