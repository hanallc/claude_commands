"""Check the comparison of the changes that Studio shows before and after the move."""
from __future__ import annotations

import io
import json
import os
import shutil
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from typing import cast, override
from unittest.mock import patch

from scripts.agents.remote import local_machine
from scripts.lib.user_zone import user_zone
from scripts.production import change_move, change_review, change_routing, check_changes_view, item_changes, list_records, list_settings, staff, the_list
from scripts.production.test_change_move import ASK, MOMENT, QUESTION, SLOT, row, table
from scripts.review_links import list_page, page_frame, review_actions, review_events, review_items, review_page
from scripts.review_links.list_page_test_support import MORTY, OWNER, ListPageFixture

OPEN, WORKS, WAITING, STORED, BLANK, WITHDRAWN = (f"sdlc/C{number}" for number in range(1, 7))
FEEDBACK = review_events.ReviewLog(ASK.time, "nate", "feedback: The light is red.", "feedback-1")
ANSWER = review_events.ReviewLog(ASK.time, "sdlc", "Answer: The light is green.")
WITHDRAWAL = review_events.ReviewLog(ASK.time, "sdlc", f"{change_review.WITHDRAWAL_PREFIX}The light is obsolete.")
COUNT_LINE = "count line of an item"
ACTIVE = "open to open | no verdict | different: active"


def differs[**P, R](function: Callable[P, R], key: str, value: R, *, moved: bool = True) -> Callable[P, R]:
    """Give a different value for one change in one of the two views."""
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        named = any(isinstance(argument, review_items.ReviewItem) and argument.key == key for argument in args)
        return value if named and item_changes.moved() is moved else function(*args, **kwargs)
    return run


class CheckChangesViewTests(ListPageFixture):
    items: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}))
        tables = self.root / "change-reviews"
        tables.mkdir(exist_ok=True)
        source = tables / "change-review - sdlc.md"
        document = self.root / "sdlc-production.md"
        _ = document.write_text(f"# sdlc\n\n{change_review.LIST_HEADER} `{source}`\n")
        members = staff.StaffSnapshot((MORTY, replace(OWNER, doc=staff.LiveDoc(local_machine(), document))))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=members))
        self.items = {}
        rows: list[dict[str, str]] = []
        verdicts = {WORKS: "works", WITHDRAWN: "withdrawn"}
        events = {WORKS: (FEEDBACK,), WAITING: (ASK,), WITHDRAWN: (WITHDRAWAL,)}
        for key in (OPEN, WORKS, WAITING, BLANK, WITHDRAWN):
            item = self.add(f"Check {key}")
            if key != WITHDRAWN:
                _ = the_list.link(MORTY.id, item.id, (key,), source="nate")
            self.items[key] = item.id
            cells = row(key.partition("/")[2], item, verdict=verdicts.get(key, ""), events=events.get(key, ()))
            rows.append({**cells, "Item": ""} if key == BLANK else cells)
        rows.append({**rows[0], "#": "C4", "Item": ""})
        _ = source.write_text(table(*({**cells, "Producer": str(OWNER.id), "Production": str(OWNER.id)} for cells in rows)))
        for name in ("one", "two", "three", "four"):
            _ = source.with_name(f"change-review - {name}.md").write_text(table())
        _ = shutil.copytree(tables, self.root / "tables/saved")
        _ = change_routing.delivery_path(self.root / "reviews", source, "C3").write_text(
            json.dumps({"question": {"question_id": SLOT, "text": QUESTION}}))
        _ = shutil.copytree(self.root / "state", self.root / "backup/list")
        for key, identity in self.items.items():
            history = change_move.read(key, source, list_records.load(MORTY.id, identity), members)
            change_move.save(MORTY.id, identity, history, MOMENT)
        list_settings.write_routes(list_records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})

    def check(self, *arguments: str) -> tuple[int, str]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(output):
            code = check_changes_view.main(["--backup", str(self.root / "backup"), "--tables", str(self.root / "tables"),
                                            "--moved-at", MOMENT.isoformat(), "--json", str(self.root / "result.json"), *arguments])
        return code, output.getvalue()

    def result(self) -> check_changes_view.Result:
        return cast(check_changes_view.Result, json.loads((self.root / "result.json").read_text()))

    def expected(self, *, permitted: int, after_move: int, classes: list[check_changes_view.ClassRow],
                 total_before: int = 6) -> check_changes_view.Result:
        """Give the result of a check with no fault. The time of the check comes from the result."""
        return {"time": self.result()["time"], "total_before": total_before, "total": 6, "different": 0, "permitted": permitted,
                "after_move": after_move, "classes": classes}

    def place(self, key: str) -> str:
        return f"{key} on {self.items[key]}"

    def test_views(self) -> None:
        always: list[check_changes_view.ClassRow] = [
            {"class": label, "count": 1, "permitted": True, "examples": [self.place(key)]}
            for label, key in ((check_changes_view.BLANK_NUMBER, BLANK), (check_changes_view.WITHDRAWN, WITHDRAWN))]
        start = datetime.now(user_zone())
        code, output = self.check()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.result(), self.expected(permitted=2, after_move=0, classes=always))
        time = datetime.fromisoformat(self.result()["time"])
        self.assertEqual(time.utcoffset(), start.utcoffset())
        self.assertTrue(start <= time <= datetime.now(user_zone()))
        for entry in always:
            self.assertIn(f"PERMITTED 1 | {entry['class']} | {entry['examples'][0]}\n", output)
        self.assertIn("PASS: 6 changes; 0 different, 2 permitted, 0 on items that changed after the move", output)

        no_active_button = patch.object(review_page, "linked_change_actions",
                                        differs(review_page.linked_change_actions, OPEN, ()))

        @contextmanager
        def edited(key: str, edit: Callable[[review_items.ReviewItem], review_items.ReviewItem | None], *,
                   moved: bool = True) -> Generator[None]:
            """Give a different change, or no change, to one of the two views."""
            every_change, read_changes = review_items.change_items, review_page.read_linked_changes

            def changed(changes: Iterable[review_items.ReviewItem]) -> Iterator[review_items.ReviewItem]:
                for change in changes:
                    result = edit(change) if change.key == key and item_changes.moved() is moved else change
                    if result is not None:
                        yield result

            def every(*args: object, **options: object) -> list[review_items.ReviewItem]:
                return list(changed(cast(Callable[..., list[review_items.ReviewItem]], every_change)(*args, **options)))

            def linked(*args: object, **options: object) -> dict[str, review_items.ReviewItem]:
                changes = cast(Callable[..., dict[str, review_items.ReviewItem]], read_changes)(*args, **options)
                return {change.key: change for change in changed(changes.values())}

            with patch.object(review_items, "change_items", every), patch.object(review_page, "read_linked_changes", linked):
                yield

        def cell(key: str, name: str, value: str) -> AbstractContextManager[object]:
            def edit(change: review_items.ReviewItem) -> review_items.ReviewItem:
                assert isinstance(change.source, review_items.ChangeSource)
                return replace(change, source=replace(change.source, row=change.source.row | {name: value}))
            return edited(key, edit)

        scan = list_records.scan_list_records

        def edited_item(edit: Callable[[list_records.ListItem], list_records.ListItem], *,
                        moved: bool) -> AbstractContextManager[object]:
            """Give a different item of the open change to one of the two views."""
            def run(*, require_root: bool = False) -> tuple[list_records.ScannedListRow, ...]:
                return tuple(replace(entry, item=edit(entry.item))
                             if entry.item.id == self.items[OPEN] and item_changes.moved() is moved else entry
                             for entry in scan(require_root=require_root))
            return patch.object(list_records, "scan_list_records", run)

        def unread_before() -> AbstractContextManager[object]:
            """Give an unread answer to the change with no number, in the old view only."""
            return patch.object(review_page, "unread_linked_change_answers", differs(
                review_page.unread_linked_change_answers, BLANK, (ANSWER,), moved=False))

        for case, change, expected in (
            ("active button", no_active_button, {ACTIVE: self.place(OPEN)}),
            ("pressed button", patch.object(review_page, "linked_verdict_action", differs(
                review_page.linked_verdict_action, OPEN, page_frame.VerdictAction.NOT_FIXED)),
             {"open to open | no verdict | different: pressed": self.place(OPEN)}),
            ("new row", patch.object(review_actions, "linked_change_target", differs(
                review_actions.linked_change_target, OPEN, None, moved=False)),
             {"shown now, not before: open | no verdict": self.place(OPEN), COUNT_LINE: f"count line on {self.items[OPEN]}"}),
            ("lost question", patch.object(review_page, "linked_change_state", differs(
                review_page.linked_change_state, WAITING, review_items.ReviewState.OPEN)),
             {"waiting to open | no verdict | different: state, card": self.place(WAITING)}),
            ("lost feedback line", edited(WORKS, lambda change: replace(change, log=())),
             {"closed to closed | works or fine | different: log, feedback, card": self.place(WORKS)}),
            ("lost words of a question", edited(WAITING, lambda change: replace(change, log=tuple(
                replace(event, words="question: Other words.") for event in change.log))),
             {"waiting to waiting | no verdict | different: log, card": self.place(WAITING)}),
            ("title", edited(OPEN, lambda change: replace(change, title="Other words.")),
             {"open to open | no verdict | different: title, row": self.place(OPEN)}),
            ("verdict", cell(WORKS, "Verdict", "works: other words"),
             {"closed to closed | works or fine | different: verdict": self.place(WORKS)}),
            ("check text", cell(OPEN, "How to check", "Other words."),
             {"open to open | no verdict | different: check, card": self.place(OPEN)}),
            ("image", cell(OPEN, "Image", "0123456789abcdef"),
             {"open to open | no verdict | different: image": self.place(OPEN)}),
            ("new-answer mark", patch.object(review_page, "unread_linked_change_answers", differs(
                review_page.unread_linked_change_answers, OPEN, (FEEDBACK,))),
             {"open to open | no verdict | different: answer, row": self.place(OPEN)}),
            ("withdrawn change that the page still shows", patch.object(review_page, "withdrawn_change", differs(
                review_page.withdrawn_change, WITHDRAWN, False)),
             {"withdrawn, but shown in the new view": self.place(WITHDRAWN),
              "shown now, not before: done, not closed | withdrawn": self.place(WITHDRAWN),
              COUNT_LINE: f"count line on {self.items[WITHDRAWN]}"}),
            ("change that the move withdrew", cell(OPEN, "Verdict", change_review.WITHDRAWN),
             {"not shown now: was open | withdrawn": self.place(OPEN), COUNT_LINE: f"count line on {self.items[OPEN]}"}),
            ("lost withdrawal", cell(WITHDRAWN, "Verdict", ""),
             {"shown now, not before: done, not closed | no verdict": self.place(WITHDRAWN),
              COUNT_LINE: f"count line on {self.items[WITHDRAWN]}"}),
            ("lost log of a withdrawn change", edited(WITHDRAWN, lambda change: replace(change, log=())),
             {"withdrawn | different: log": self.place(WITHDRAWN)}),
            ("title of a withdrawn change", edited(WITHDRAWN, lambda change: replace(change, title="Other words.")),
             {"withdrawn | different: title": self.place(WITHDRAWN)}),
            ("table cell of a withdrawn change", cell(WITHDRAWN, "How to check", "Other words."),
             {"withdrawn | different: cells": self.place(WITHDRAWN)}),
            ("withdrawn change filed before the move, not in the old view", edited(WITHDRAWN, lambda _: None, moved=False),
             {"filed before the move, not in the old view: withdrawn": self.place(WITHDRAWN)}),
            ("lost link of a withdrawn change", edited_item(
                lambda item: replace(item, reviews=(*item.reviews, WITHDRAWN)), moved=False),
             {"withdrawn, and the item does not name it now": f"{WITHDRAWN} on {self.items[OPEN]}"}),
            ("other state of a change with no number", patch.object(review_page, "linked_change_state", differs(
                review_page.linked_change_state, BLANK, review_items.ReviewState.WAITING)),
             {"shown now, not before: waiting | no verdict | different: active, state, card": self.place(BLANK),
              COUNT_LINE: f"count line on {self.items[BLANK]}"}),
            ("waiting reason", edited(WAITING, lambda change: replace(change, waiting_why="Other words.")),
             {"waiting to waiting | no verdict | different: card": self.place(WAITING)}),
            ("lost change of no item", edited(STORED, lambda _: None), {"not read now | no verdict": STORED}),
            ("verdict of a change of no item", cell(STORED, "Verdict", "works"),
             {"shown on no item | no verdict to works or fine | different: verdict": STORED}),
            ("lost new-answer mark, not read on the item", unread_before(),
             {"shown now, not before: open | no verdict | different: answer, row": self.place(BLANK),
              COUNT_LINE: f"count line on {self.items[BLANK]}"}),
        ):
            with self.subTest(case=case), change:
                code, output = self.check()
                self.assertEqual(code, 1, output)
                result = self.result()
                self.assertEqual({entry["class"]: entry["examples"] for entry in result["classes"] if not entry["permitted"]},
                                 {label: [place] for label, place in expected.items()})
                lost = "not read now | no verdict" in expected
                new = any(label.startswith("filed before the move") for label in expected)
                self.assertEqual((result["total_before"], result["total"], result["different"]), (6 - new, 6 - lost, len(expected)))
                for label, place in expected.items():
                    self.assertIn(f"DIFFERENT 1 | {label} | {place}\n", output)

        with self.subTest(case="permitted class"), no_active_button:
            code, output = self.check("--permit", ACTIVE)
            self.assertEqual(code, 0, output)
            self.assertIn(f"PERMITTED 1 | {ACTIVE} | {self.place(OPEN)}\n", output)
            self.assertEqual(self.result(), self.expected(permitted=3, after_move=0, classes=[
                {"class": ACTIVE, "count": 1, "permitted": True, "examples": [self.place(OPEN)]}, *always]))

        with self.subTest(case="change filed before the move, not in the old view"), edited(OPEN, lambda _: None, moved=False):
            code, output = self.check()
            self.assertEqual(code, 1, output)
            self.assertIn(f"DIFFERENT 1 | filed before the move, not in the old view: open | no verdict | {self.place(OPEN)}\n", output)

        with (self.subTest(case="withdrawn change with no date, not in the old view"), edited(WITHDRAWN, lambda _: None, moved=False),
              edited(WITHDRAWN, lambda change: replace(
                  change, times=replace(change.times, filed=review_items.NoReviewDate.ABSENT)))):
            code, output = self.check()
            self.assertEqual(code, 1, output)
            self.assertIn(f"DIFFERENT 1 | filed before the move, not in the old view: withdrawn | {self.place(WITHDRAWN)}\n", output)

        with (self.subTest(case="change filed after the move"), edited(OPEN, lambda _: None, moved=False),
              edited(OPEN, lambda change: replace(change, times=replace(change.times, filed=MOMENT)))):
            code, output = self.check()
            self.assertEqual(code, 0, output)
            self.assertEqual(self.result(), self.expected(permitted=2, after_move=2, classes=always, total_before=5))
            for label in ("shown now, not before: open | no verdict", COUNT_LINE):
                self.assertIn(f"CHANGED AFTER THE MOVE 1 | {label}\n", output)

        kept = frozenset({(ANSWER.words.removeprefix("Answer: "), ANSWER.time)})
        with (self.subTest(case="answer read on the item"), unread_before(),
              patch.object(review_page, "read_change_answers", return_value=kept)):
            code, output = self.check()
            self.assertEqual(code, 0, output)
            self.assertEqual(self.result(), self.expected(permitted=2, after_move=0, classes=[
                {"class": check_changes_view.ANSWER_READ, "count": 1, "permitted": True, "examples": [self.place(BLANK)]}, always[1]]))

        for case, fault in (("page", patch.object(list_page, "render_item_changes", side_effect=OSError("No data."))),
                            ("record", patch.object(review_items, "change_history_fields", side_effect=OSError("No data.")))):
            with self.subTest(case=f"unreadable {case}"), fault:
                code, output = self.check()
                self.assertEqual(code, 2, output)
                self.assertRegex(output, r"(?s)^Traceback .*OSError: No data\.\n$")

        event = list_records.ItemChange(
            MOMENT, list_records.FieldChange("Updated", {"state": list_records.ItemState.DELIVERED}), check_changes_view.MOVE_SOURCE)
        for case, time, cause in (("early", MOMENT - timedelta(seconds=1), "--moved-at is earlier than the move"),
                                  ("no zone", MOMENT.replace(tzinfo=None), "--moved-at has no zone")):
            with self.subTest(case=f"move time: {case}"), edited_item(lambda item: replace(item, log=(*item.log, event)), moved=True):
                code, output = self.check("--moved-at", time.isoformat())
                self.assertEqual(code, 2, output)
                self.assertIn(cause, output)

        with self.subTest(case="no browser manifest"), patch.object(list_page, "change_card_browser", return_value=None):
            code, output = self.check()
            self.assertEqual(code, 2, output)
            self.assertIn("without the browser manifest", output)

        with self.subTest(case="changed table"):
            saved = self.root / "tables/saved/change-review - one.md"
            text = saved.read_text()
            _ = saved.write_text(text + "\n")
            code, output = self.check()
            self.assertEqual((code, output), (2, f"{saved.name}: the change table is not the table of the move\n"))
            _ = saved.write_text(text)

        with (self.subTest(case="item changed after the move"),
              patch.object(the_list, "now", return_value=MOMENT + timedelta(hours=1))):
            _ = the_list.update(MORTY.id, self.items[OPEN], {"latest_status": "The switch is blue."}, source="morty")
            rows = self.root / "rows.tsv"
            with no_active_button:
                code, output = self.check("--rows", str(rows))
            self.assertEqual(code, 0, output)
            self.assertIn(f"CHANGED AFTER THE MOVE 1 | {ACTIVE}\n", output)
            self.assertEqual(self.result(), self.expected(permitted=2, after_move=1, classes=always))
            self.assertIn(f"{ACTIVE}\tafter the move\t{self.place(OPEN)}\t", rows.read_text())
            with self.subTest(case="change withdrawn after the move"), cell(OPEN, "Verdict", change_review.WITHDRAWN):
                code, output = self.check()
                self.assertEqual(code, 0, output)
                self.assertIn("CHANGED AFTER THE MOVE 1 | not shown now: was open | withdrawn\n", output)
                self.assertIn(f"PERMITTED 2 | {check_changes_view.WITHDRAWN} | ", output)
                self.assertIn(self.place(OPEN), output)
            with self.subTest(case="lost change on an item changed after the move"), edited(OPEN, lambda _: None):
                code, output = self.check()
                self.assertEqual(code, 1, output)
                self.assertIn(f"DIFFERENT 1 | not read now | no verdict | {OPEN}\n", output)
                self.assertNotIn("not shown now", output)
                self.assertEqual(self.result()["different"], 1)
            with (self.subTest(case="row not shown on an item changed after the move"),
                  patch.object(review_actions, "linked_change_target", differs(review_actions.linked_change_target, OPEN, None))):
                code, output = self.check()
                self.assertEqual(code, 1, output)
                self.assertIn(f"DIFFERENT 1 | not shown now: was open | no verdict | {self.place(OPEN)}\n", output)
                self.assertEqual(self.result()["different"], 1)

        with self.subTest(case="item closed with no later log time"):
            _ = the_list.close(MORTY.id, self.items[WORKS], "Finished.", source="nate")
            code, output = self.check()
            self.assertEqual(code, 1, output)
            self.assertIn(f"DIFFERENT 1 | item Working to Closed | item on {self.items[WORKS]}\n", output)
