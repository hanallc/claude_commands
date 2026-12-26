"""Check Plan rows, open items and approval results in a private List."""

import hashlib
import html
import json
import re
import shutil
import time
import unittest
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_stop import admission
from scripts.production import list_records, list_settings, plan_approval, plan_document, plan_press, plan_results, staff, the_list, workflow
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem
from scripts.production.test_plan_approval import BUTTONS, busy_item, line
from scripts.production.test_workflow import with_words
from scripts.review_links import change_page, list_page, plan_panel, send_hold
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OTHER, OWNER, load_tests as load_tests
from scripts.review_links.test_list_page_plan_approval import deliveries
from scripts.review_links.test_list_page_step import row_html, state_cell


class PlanPanelTests(ListPageFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)

    def page(self, show: str = "all", *, source: list_page.StudioRows = list_page.StudioRows.PUBLISHED) -> str:
        return list_page.render(self.root / "reviews", query=f"show={show}", include_counts=False,
                                rows_from=source).decode()

    def detail(self, plan: ListItem) -> str:
        root = self.root / "reviews"
        entry = list_page.ListRecord(MORTY.id, list_records.load(MORTY.id, plan.id))
        return list_page.render_item_detail(root, entry, status=change_page.DeliveryStatus(root),
                                            review_records=list_page.LinkedReviewRead.FROM_DISK).decode()

    def member(self, plan: ListItem, state: ItemState) -> ListItem:
        item = the_list.add(MORTY.id, f"Check {plan.title} in {state}", owner=OWNER.id, source="nate",
                            changes={"item_type": ItemType.BUG, "part_of": plan.number,
                                     "state": ItemState.NEW if state is ItemState.CLOSED else state})
        if state is ItemState.CLOSED:
            return the_list.close(MORTY.id, item.id, "Complete.", source="nate")
        return item

    def document(self, plan: ListItem, text: str) -> Path:
        path = self.root / f"{plan.id}.md"
        _ = path.write_text(text, encoding="utf-8")
        _ = plan_document.save_document(MORTY.id, plan.id, path, "draft")
        return path

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_approval_takes_an_answered_plan_out_at_the_press(self) -> None:
        plan = self.add("Prepare the build", ItemState.NEW, item_type=ItemType.PLAN)
        _ = self.document(plan, "### Item 3 — Draft\n**After:** none\n")
        plan = self.answer_question_on(plan)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=answered")
            self.studio_review_check(f"const item=row({plan.number});" + r"""
 const send=window.fetch.bind(window);
 let refuse;
 window.fetch=(path,options={})=>options.method!=='POST' ? send(path,options) : new Promise(resolve=>{
  refuse=()=>resolve(Response.json({reason:'Disk full.'},{status:400}));
 });
 const detail=await openRow(item);
 check(item.getClientRects().length,'The plan starts in Answered.');
 detail.querySelector('button[value="approve-plan"]').click();
 check(!item.getClientRects().length,'Approval takes the plan out at the press.');
 await until(()=>refuse);
 refuse();
 await until(()=>item.getClientRects().length && item.textContent.includes('Disk full.'));
""")

    def test_counted_pill_filter_and_member_table(self) -> None:
        cases: tuple[tuple[str, tuple[ItemState, ...], str, str, str], ...] = (
            ("Active", (ItemState.QUEUED, ItemState.WORKING), "Working", "working", "0 of 2 closed"),
            ("Waiting", (ItemState.QUEUED,), "Queued", "new", "0 of 1 closed"),
            ("Delivered", (ItemState.CLOSED, ItemState.DELIVERED), "Delivered", "delivered", "1 of 2 closed"),
            ("Review", (ItemState.CLOSED,), "Queued", "needs-me", "1 of 1 closed"),
            ("Empty", (), "Queued", "new", "0 of 0"),
            ("Draft", (), "New", "new", ""),
        )
        plans = [self.add(title, ItemState.WORKING if states else ItemState.NEW, item_type=ItemType.PLAN)
                 for title, states, _, _, _ in cases]
        empty = plans[4]
        _ = the_list.record_plan_approval(MORTY.id, empty.id, list_records.PlanApproved("a" * 64, "Add to queue"))
        groups = [[self.member(plan, state) for state in states]
                  for plan, (_, states, _, _, _) in zip(plans, cases, strict=True)]
        pages = {show: self.page(show) for show in ("working", "new", "delivered", "needs-me")}
        for plan, members, (_, _, pill, show, count) in zip(plans, groups, cases, strict=True):
            with self.subTest(plan=plan.title):
                row = row_html(pages[show], plan)
                cell = state_cell(row)
                self.assertIn(f">{pill}</span>", cell)
                self.assertEqual(">Needs me</span>" in cell, show == "needs-me")
                self.assertNotIn(" hidden", row.split(">", 1)[0])
                other = "new" if show == "working" else "working"
                self.assertIn(" hidden", row_html(pages[other], plan).split(">", 1)[0])
                self.assertIn('class="list-eta-text">—</span>', row)
                self.assertNotIn("data-late-reason", row)
                detail = self.detail(plan)
                if not count:
                    self.assertNotRegex(cell, r"\d+ of \d+")
                    self.assertNotRegex(detail, r"data-plan-items(?![^>]*hidden)")
                    continue
                self.assertIn(count, cell)
                self.assertIn(f"Items · {count}", detail)
                table = detail.split("data-plan-items", 1)[1].split("</table>", 1)[0]
                self.assertEqual(re.findall(r"<th[^>]*>([^<]+)</th>", table), ["Item", "State"])
                rows = [match[1] for match in re.finditer(r"<tr[^>]*>(.*?)</tr>", table)][1:]
                self.assertEqual(len(rows), len(members))
                for member, content in zip(members, rows, strict=True):
                    self.assertRegex(content, rf'<a [^>]*href="[^"]+">#{member.number}</a>')
                    self.assertIn(member.title, content)
                    self.assertIn(f">{member.state}</span>", content)

    def test_items_follow_the_plan_document_before_and_after_a_press(self) -> None:
        plan = self.add("Release", ItemState.NEW, item_type=ItemType.PLAN)
        _ = the_list.reserve_numbers(MORTY.id, 1)
        for state in (ItemState.NEW, ItemState.QUEUED, ItemState.WORKING):
            _ = self.member(plan, state)
        _ = the_list.reserve_numbers(MORTY.id, 2)
        _ = self.member(plan, ItemState.DELIVERED)
        text = line(8, "Build") + line(3, "Check") + line(5, "Publish") + line(6, "Other")
        cases: tuple[tuple[bytes | None, list[int]], ...] = (
            (None, [3, 4, 5, 8]),
            (text.encode() + b"\xff", [3, 4, 5, 8]),
            (text.encode(), [8, 3, 5, 4]),
        )
        for document, expected in cases:
            with self.subTest(document=document):
                if document is not None:
                    path = self.document(plan, text)
                    _ = path.write_bytes(document)
                numbers = re.findall(r'data-plan-number="(\d+)"', self.detail(plan))
                self.assertEqual([int(number) for number in numbers], expected)

        rows = (plan_press.LineResult(3, "Check", False, plan_press.Unchanged("Working")),
                plan_press.LineResult(5, "Publish", True, plan_press.Started("notice")),
                plan_press.LineResult(8, "Build", False, plan_press.Unchanged("Delivered")))
        done = plan_press.CompletePress("c" * 32, "Work on now", hashlib.sha256(text.encode()).hexdigest(),
                                        rows, (), (), {3: "No change", 5: "Started", 8: "Delivered"}, NOW)
        plan_press.write(MORTY.id, plan.id, done)
        results = re.findall(r'<tr data-plan-number="(\d+)">.*?<td>([^<]*)</td></tr>', self.detail(plan))
        self.assertEqual(results, [("8", "Delivered"), ("3", "No change"), ("5", "Started"), ("4", "")])

    def test_buttons_use_the_document_that_orders_the_table(self) -> None:
        plan = self.add("Release", ItemState.NEW, item_type=ItemType.PLAN)
        first = line(self.member(plan, ItemState.NEW).number, "Build")
        second = line(self.member(plan, ItemState.QUEUED).number, "Publish")
        text = second + first
        path = self.document(plan, text)
        load = plan_panel.load

        def edit_after_load(keeper: staff.StaffId, item: ListItem,
                            model: list_settings.Model) -> plan_panel.PlanDetail | plan_panel.NoPanel:
            panel = load(keeper, item, model)
            _ = path.write_text(first + second, encoding="utf-8")
            return panel

        with patch.object(plan_panel, "load", edit_after_load):
            detail = self.detail(plan)
        self.assertEqual(re.findall(r'data-plan-number="(\d+)"', detail), ["3", "2"])
        revision = hashlib.sha256(text.encode()).hexdigest()
        self.assertEqual(re.findall(r'value="approve-plan" data-revision="([^"]+)"', detail), [revision, revision])
        self.assertEqual(plan_press.approved_text(MORTY.id, revision).read_text(encoding="utf-8"), text)

    def test_count_keeps_saved_marks_and_replaces_only_needs_me(self) -> None:
        for mark, state, action in ((ItemMark.NEW_ANSWER, ItemState.DELIVERED, "read"),
                                    (ItemMark.PAUSED, ItemState.WORKING, "unpause")):
            with self.subTest(mark=mark):
                plan = self.add(f"Check {mark}", item_type=ItemType.PLAN, marks=frozenset({mark, ItemMark.NEEDS_ME}))
                store = list_records.item_store(MORTY.id)
                # Only the saved New answer mark can enable Mark read here.
                with store.locked():
                    the_list.save_item(store, replace(plan, unread_since=list_records.NoTimestamp.UNSET))
                _ = self.member(plan, state)
                row = row_html(self.page(), plan)
                attributes = row.split(">", 1)[0]
                self.assertIn(f'data-state="{state}"', attributes)
                self.assertIn(f'data-marks="{html.escape(json.dumps([mark]))}"', attributes)
                self.assertIn('data-needs-me="false"', attributes)
                self.assertIn(f'value="{action}"', self.detail(plan))
                saved = list_records.load(MORTY.id, plan.id)
                reply = list_page.action_state(MORTY.id, saved, status=change_page.DeliveryStatus(self.root / "reviews"))
                self.assertEqual((reply["item_state"], reply.get("item_marks")), (state, json.dumps([mark])))

    def test_only_the_delivered_member_has_a_delivery_key(self) -> None:
        plan = self.add("Check the release", ItemState.NEW, item_type=ItemType.PLAN)
        _ = the_list.record_plan_approval(MORTY.id, plan.id, list_records.PlanApproved("b" * 64, "Work on now"))
        member = self.member(plan, ItemState.DELIVERED)
        page = self.page()
        row = row_html(page, plan)
        self.assertIn(">Delivered</span>", state_cell(row))
        self.assertNotIn("data-delivery-key=", row)
        self.assertIn(f'data-delivery-key="{MORTY.id}/{member.id}/', row_html(page, member))

    def test_moved_line_without_an_index_row_uses_the_queued_word(self) -> None:
        path = conf.path("workflow")
        _ = path.write_text(with_words(path.read_text(encoding="utf-8"), {"states.queued": "Waiting"}), encoding="utf-8")
        moved = plan_approval.LineResult(3, "Review", True, plan_approval.Moved())
        approval = plan_approval.PlanApprovalResult("c" * 64, (moved,), (), True)
        words = plan_results.results(approval, {}, staff.snapshot(), lambda item: item.title,
                                   complete=False, definition=workflow.read(), button="Work on now",
                                   producer=MORTY.name)
        self.assertEqual(words[3], "Waiting")

    def test_a_moved_item_that_its_owner_started_shows_its_present_state(self) -> None:
        item = self.add("Review", ItemState.WORKING, item_type=ItemType.BUG)
        moved = plan_approval.LineResult(item.number, item.title, True, plan_approval.Moved())
        approval = plan_approval.PlanApprovalResult("c" * 64, (moved,), (), True)
        rows = {row.number: row.summary for row in the_list.list_folder_projections(MORTY.id).rows}
        words = plan_results.results(approval, rows, staff.snapshot(), lambda item: item.title,
                                     complete=True, definition=workflow.read(), button="Work on now", producer=MORTY.name)
        self.assertEqual(words, {item.number: "Working"})

    def test_both_buttons_explain_a_missing_owner_and_use_the_configured_words(self) -> None:
        config = conf.path("workflow")
        words = with_words(config.read_text(encoding="utf-8"), {
            "states.delivered": "Ready for review", "states.new": "Fresh", "buttons.work_on_now": "Begin",
            "buttons.add_to_queue": "Line up"})
        _ = config.write_text(words, encoding="utf-8")
        _ = self.add("Review", ItemState.NEW, number=4, item_type=ItemType.BUG)
        items = {row.number: row.summary for row in the_list.list_folder_projections(MORTY.id).rows}
        lines = (plan_press.LineResult(2, "Draft", True, plan_press.Unchanged("No owner")),
                 plan_press.LineResult(3, "Publish", False, plan_press.Unchanged("Delivered")),
                 plan_press.LineResult(4, "Review", False, plan_press.Unchanged("New")),
                 plan_press.LineResult(5, "Unreadable", False, plan_press.Unchanged("New")))
        result = plan_press.PlanApprovalResult("b" * 64, lines, (), True)
        for button in BUTTONS:
            with self.subTest(button=button):
                texts = plan_results.results(result, items, staff.snapshot(), lambda item: item.title,
                                             complete=True, definition=workflow.read(), button=button,
                                             producer=MORTY.name)
                prefix = "Did not start: " if button == "Work on now" else "Not added: "
                word = "Begin" if button == "Work on now" else "Line up"
                self.assertEqual(texts, {2: prefix + "it has no owner.", 3: prefix + "it is Ready for review.",
                                         4: prefix + f"it is Fresh. Press {word} on the item.",
                                         5: prefix + "it is Fresh."})

    def test_only_the_press_changes_the_row_version_and_the_result_column(self) -> None:
        plan = self.add("Package", ItemState.NEW, item_type=ItemType.PLAN)
        outside = self.add("Existing work", item_type=ItemType.BUG)
        text = line(outside.number, outside.title) + line(3, "Missing work")
        _ = self.document(plan, text)
        revision = hashlib.sha256(text.encode()).hexdigest()
        rows = (plan_press.LineResult(outside.number, outside.title, False, plan_press.Unchanged("Working")),
                plan_press.LineResult(3, "Missing work", True, plan_press.Started("notice")))
        pending = plan_press.OpenPress("c" * 32, "Work on now", revision, rows[:1], (), ())
        plan_press.write(MORTY.id, plan.id, pending)
        before = row_html(self.page(), plan).split('data-list-card-version="', 1)[1].split('"', 1)[0]
        detail = self.detail(plan)
        buttons = [match[0] for match in re.finditer(r'<button[^>]*value="approve-plan"[^>]*>', detail)]
        self.assertEqual(len(buttons), 2)
        for button in buttons:
            self.assertIn("disabled", button)
        self.assertIn("Work on now runs.", detail)
        done = plan_press.CompletePress(pending.request, pending.button, revision, rows, (), (),
                                        {outside.number: "No change", 3: "Started"}, NOW)
        plan_press.write(MORTY.id, plan.id, done)
        after = row_html(self.page(), plan).split('data-list-card-version="', 1)[1].split('"', 1)[0]
        self.assertNotEqual(before, after)
        detail = self.detail(plan)
        self.assertNotIn("Work on now runs.", detail)
        table = detail.split("data-plan-items", 1)[1].split("</table>", 1)[0]
        self.assertIn("<th>Result of Work on now, 13:00 EST</th>", table)
        existing, missing = [match[1] for match in re.finditer(r"<tr[^>]*>(.*?)</tr>", table)][1:]
        self.assertRegex(existing, rf'<a [^>]*href="[^"]+">#{outside.number}</a>')
        self.assertIn(">Working</span>", existing)
        self.assertIn("<td>No change</td>", existing)
        self.assertIn("<td>Missing work</td><td></td><td>Started</td>", missing)
        self.assertNotIn("<a ", missing)
        yesterday = replace(done, completed_at=NOW - timedelta(hours=14))
        plan_press.write(MORTY.id, plan.id, yesterday)
        self.assertIn("<th>Result of Work on now, Nov 15 23:00 EST</th>", self.detail(plan))
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        self.assertNotIn("Result of Work on now", self.detail(plan))
        plan_press.write(MORTY.id, plan.id, pending)
        self.assertNotIn("Work on now runs.", self.detail(plan))

    def test_published_count_and_version_follow_members_without_a_plan_write(self) -> None:
        first = self.add("Build", item_type=ItemType.PLAN)
        second = self.add("Ship", item_type=ItemType.PLAN)
        active = self.member(first, ItemState.WORKING)
        waiting = self.member(first, ItemState.QUEUED)
        store = list_records.item_store(MORTY.id)
        before = store.path(first.id).read_bytes()

        def version(row: str) -> str:
            return row.split('data-list-card-version="', 1)[1].split('"', 1)[0]

        published = self.page()
        original = row_html(published, first)
        records = row_html(self.page(source=list_page.StudioRows.RECORDS), first)
        self.assertEqual(original.split('<tr class="list-row">')[1].split("</tr>")[0],
                         records.split('<tr class="list-row">')[1].split("</tr>")[0])
        self.assertIn("0 of 2 closed", state_cell(original))
        self.assertIn("0 of 0", state_cell(row_html(published, second)))
        _ = the_list.close(MORTY.id, active.id, "Complete.", source="nate")
        closed = row_html(self.page(), first)
        self.assertIn("1 of 2 closed", state_cell(closed))
        self.assertNotEqual(version(closed), version(original))
        with store.locked():
            the_list.save_item(store, replace(waiting, part_of=second.number))
        moved = self.page()
        self.assertIn("1 of 1 closed", state_cell(row_html(moved, first)))
        self.assertIn("0 of 1 closed", state_cell(row_html(moved, second)))
        self.assertEqual(store.path(first.id).read_bytes(), before)

    def test_the_row_version_follows_each_item_that_the_panel_lists(self) -> None:
        plan = self.add("Package", ItemState.NEW, item_type=ItemType.PLAN)
        member = self.member(plan, ItemState.QUEUED)
        outside = self.add("Existing work", item_type=ItemType.BUG)
        other = self.add("Different work", item_type=ItemType.BUG)
        done = plan_press.CompletePress(
            "c" * 32, "Work on now", "b" * 64,
            (plan_press.LineResult(outside.number, outside.title, False, plan_press.Unchanged("Working")),),
            (), (), {outside.number: "No change"}, NOW)
        plan_press.write(MORTY.id, plan.id, done)
        end = NOW + timedelta(minutes=2)

        def version(source: list_page.StudioRows, moment: datetime = NOW) -> str:
            with patch.object(time, "time", return_value=moment.timestamp()):
                row = row_html(self.page(source=source), plan)
            return row.split('data-list-card-version="', 1)[1].split('"', 1)[0]

        sources = tuple(list_page.StudioRows)
        for item in (outside, member):
            _ = the_list.park(MORTY.id, item.id, end, source="nate")
            for source in sources:
                with self.subTest(item=item.title, source=source):
                    self.assertEqual(version(source), version(source, NOW + timedelta(minutes=1)))
                    self.assertNotEqual(version(source), version(source, end))
            _ = the_list.unpark(MORTY.id, item.id, source="nate")
        for source in sources:
            with self.subTest(source=source):
                before = version(source)
                _ = the_list.update(MORTY.id, other.id, {"next_step": f"Read the notes for {source}"}, source="morty")
                self.assertEqual(version(source), before)
                marks = list_records.load(MORTY.id, outside.id).marks ^ {ItemMark.PAUSED}
                _ = the_list.update(MORTY.id, outside.id, {"marks": marks}, source="morty")
                self.assertNotEqual(version(source), before)
        _ = plan_press.path(MORTY.id, plan.id).write_text("{", encoding="utf-8")
        for source in sources:
            self.assertTrue(version(source))

    def test_a_result_gives_the_short_title_with_each_item_number(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "max_chars.plan_result_title=30\n")
        plan = self.add("Package", ItemState.NEW, item_type=ItemType.PLAN)
        first = self.add("Draft the plan", item_type=ItemType.BUG)
        second = self.add("One operation approves a plan and makes its items", item_type=ItemType.BUG)
        third = self.add("Publish", ItemState.QUEUED, item_type=ItemType.BUG)
        text = line(third.number, third.title, owner=OWNER.name,
                    after=f"item {first.number}, item {second.number}")
        _ = the_list.wait_after(MORTY.id, third.id, (first.number, second.number), "", source="nate")
        result = plan_approval.approve(MORTY.id, plan.id, text, "Work on now", "a" * 32)
        self.assertTrue(result.approved)
        press = plan_press.read(MORTY.id, plan.id)
        assert isinstance(press, plan_press.CompletePress)
        self.assertEqual(press.texts, {third.number: f"Rank 1. After #{first.number} Draft the plan and "
                                       + f"#{second.number} One operation approves a plan…"})

    def test_approval_buttons_follow_the_document_revision(self) -> None:
        plan = self.add("Release", ItemState.NEW, item_type=ItemType.PLAN)
        self.assertNotIn('value="approve-plan"', self.detail(plan))
        _ = the_list.reserve_numbers(MORTY.id, 1)
        text = line(2, "Draft", owner=OWNER.name)
        path = self.document(plan, text)
        revision = hashlib.sha256(text.encode()).hexdigest()
        detail = self.detail(plan)
        self.assertIn("Close item", detail)
        self.assertEqual(re.findall(r'data-choice="([^"]+)">([^<]+)</button>', detail),
                         [("Work on now", "Work on now"), ("Add to queue", "Add to queue")])
        self.assertEqual(plan_approval.approved_text(MORTY.id, revision).read_text(encoding="utf-8"), text)
        _ = plan_approval.approve(MORTY.id, plan.id, text, "Add to queue", "a" * 32)
        self.assertNotIn('value="approve-plan"', self.detail(plan))
        before = row_html(self.page(), plan).split('data-list-card-version="', 1)[1].split('"', 1)[0]
        changed = text + line(99, "Publish", owner=OWNER.name)
        _ = path.write_text(changed, encoding="utf-8")
        after = row_html(self.page(), plan).split('data-list-card-version="', 1)[1].split('"', 1)[0]
        self.assertNotEqual(before, after)
        self.assertEqual(self.detail(plan).count('value="approve-plan"'), 2)
        with patch.object(the_list, "add", side_effect=OSError("The item file is busy.")):
            result = plan_approval.approve(MORTY.id, plan.id, changed, "Add to queue", "b" * 32)
        self.assertFalse(result.approved)
        self.assertEqual(self.detail(plan).count('value="approve-plan"'), 2)
        closed = the_list.close(MORTY.id, plan.id, "Finished.", source="nate")
        status = change_page.DeliveryStatus(self.root / "reviews")
        self.assertEqual(list_page.action_state(MORTY.id, closed, status=status).get("plan_count"), "")
        self.assertNotIn('value="approve-plan"', self.detail(plan))
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        self.assertNotIn("plan_count", list_page.action_state(MORTY.id, closed, status=status))

    def test_a_moved_plan_shows_the_buttons_only_after_a_document_change(self) -> None:
        plan = self.add("Release", ItemState.QUEUED, item_type=ItemType.PLAN)
        texts = line(2, "Draft", owner=OWNER.name), line(3, "Publish", owner=OTHER.name)
        for text in (texts[0], "".join(texts)):
            path = self.document(plan, text)
            self.assertEqual(self.detail(plan).count('value="approve-plan"'), 2)
            revision = hashlib.sha256(text.encode()).hexdigest()
            _ = the_list.record_plan_move(MORTY.id, plan.id, revision, the_list.NotRecorded.NO_ANSWER, source="Owner move")
            self.assertNotIn('value="approve-plan"', self.detail(plan))
        changed = "".join(texts) + line(4, "Review", owner=OWNER.name)
        _ = path.write_text(changed, encoding="utf-8")
        self.assertEqual(self.detail(plan).count('value="approve-plan"'), 2)
        press = list_records.PlanApproved(hashlib.sha256(changed.encode()).hexdigest(), "Add to queue")
        _ = the_list.record_plan_approval(MORTY.id, plan.id, press)
        self.assertNotIn('value="approve-plan"', self.detail(plan))
        pressed = list_records.load(MORTY.id, plan.id)
        self.assertEqual(plan_document.document(pressed), path)
        self.assertEqual(the_list.record_plan_approval(MORTY.id, plan.id, press), pressed)
        # The press replaced the moved text, so a return to that text is a new change.
        _ = path.write_text("".join(texts), encoding="utf-8")
        self.assertEqual(self.detail(plan).count('value="approve-plan"'), 2)

    def test_old_model_omits_plan_controls_styles_and_script(self) -> None:
        plan = self.add("Release", item_type=ItemType.PLAN)
        _ = self.member(plan, ItemState.QUEUED)
        _ = self.document(plan, line(2, "Draft", owner=OWNER.name))
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        page = self.page()
        self.assertNotIn("0 of 1 closed", row_html(page, plan))
        self.assertNotIn(".plan-items", page)
        self.assertNotIn("approve-plan", page)
        self.assertNotIn("data-plan-items", page)
        detail = self.detail(plan)
        self.assertNotIn("data-plan-items", detail)
        self.assertNotIn('value="approve-plan"', detail)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_one_press_keeps_the_draft_and_results_across_reloads(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\nsave.retry_seconds=1\n")
        config = conf.path("workflow")
        labels = with_words(config.read_text(encoding="utf-8"), {"buttons.add_to_queue": "Queue these items"})
        _ = config.write_text(labels, encoding="utf-8")
        plan = self.add("Prepare the build", ItemState.NEW, item_type=ItemType.PLAN)
        retry = self.add("Publish the build", ItemState.NEW, item_type=ItemType.PLAN)
        _ = the_list.reserve_numbers(MORTY.id, 6)
        _ = self.document(plan, line(3, "Draft", owner=OWNER.name)
                          + line(4, "Review", owner=OWNER.name, after="item 3")
                          + "### Item 5 — Proof\n**After:** none\n" + line(6, "Check", owner=OTHER.name))
        _ = self.document(retry, line(7, "Prepare", owner=OTHER.name) + line(8, "Publish", owner=OTHER.name))
        with deliveries(), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(r"""
 const detail=await openRow(row(1));
 const draft=detail.querySelector('[data-feedback-form] textarea');
 draft.value='Keep these notes.';
 draft.dispatchEvent(new Event('input',{bubbles:true}));
 const send=window.fetch.bind(window);
 window.approvals=[];
 let release;
 const held=new Promise(resolve=>{release=resolve;});
 let received;
 const reply=new Promise(resolve=>{received=resolve;});
 window.fetch=async(path,options={})=>{
  if(options.method==='POST'){
   const fields=new URLSearchParams(options.body);
   if(fields.get('action')==='approve-plan'){
    window.approvals.push(fields);
    if(window.approvals.length===1){
     const response=await send(path,options);
     received();
     await held;
     return response;
    }
   }
  }
  return send(path,options);
 };
 const buttons=[...detail.querySelectorAll('button[value="approve-plan"]')];
 check(!detail.querySelector('[data-plan-items]')?.getClientRects().length,'A draft has no visible table.');
 buttons.find(button=>button.textContent==='Work on now').click();
 check(buttons.length===2 && buttons.every(button=>button.disabled),'Both buttons must be disabled during approval.');
 check(detail.innerText.includes('Work on now runs.'),'The status must show the current action.');
 await reply;
 check(recordIsOpen(row(1)) && draft.value==='Keep these notes.','The pending approval must keep the draft open.');
 release();
 const panel=()=>recordDetails(row(1)).querySelector('[data-plan-items]');
 await until(()=>panel()?.querySelector('th:nth-child(3)'));
 check(panel().querySelector('th:nth-child(3)').textContent==='Result of Work on now, 13:00 EST',
       'The result heading must show the action, local time and zone.');
 const results=()=>[...panel().querySelector('table').tBodies[0].rows].map(tr=>tr.cells[2]?.textContent).join('|');
 check(results()==='Started|Rank 1. After #3 Draft|Did not start: it has no owner.|Started','The four results must match the items.');
 check(recordIsOpen(row(1)) && recordDetails(row(1)).querySelector('[data-feedback-form] textarea').value===
       'Keep these notes.','Approval must keep the item open and preserve the words.');
""")
            browser = self.chrome()
            for width in (390, 1440):
                _ = browser.command("Emulation.setDeviceMetricsOverride",
                    {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": False}, browser.session)
                self.studio_review_check(f"await until(()=>innerWidth==={width});" + r"""
 const panel=recordDetails(row(1)).querySelector('[data-plan-items]');
 const cells=[...panel.querySelector('table').tBodies[0].rows[1].cells].map(cell=>cell.getBoundingClientRect());
 const below=cells[2].top>=cells[0].bottom-1;
 check(below===(innerWidth===390),'Only a phone shows the result below the item.');
 check(!below || cells[2].width>panel.clientWidth*0.8,'The result must use the full width of the phone.');
 check(panel.scrollWidth<=panel.clientWidth,'The table must fit the box.');
""")
            _ = the_list.update(MORTY.id, "L4", {"title": "Review the draft"}, source="morty")
            busy = ExitStack()
            self.addCleanup(busy.close)
            busy.enter_context(busy_item(8))
            with patch.object(send_hold, "result_wait", return_value=0):
                self.studio_review_check(r"""
 const panel=()=>recordDetails(row(1)).querySelector('[data-plan-items]');
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>panel()?.textContent.includes('Review the draft'));
 check(recordIsOpen(row(1)) && panel().querySelector('table').tBodies[0].rows[1].cells[2]?.textContent===
       'Rank 1. After #3 Draft','The result must stay after a member changes.');
 await openRow(row(2));
 const current=()=>recordDetails(row(2));
 const buttons=()=>[...current().querySelectorAll('button[value="approve-plan"]')];
 const post=window.fetch;
 let received;
 const reply=new Promise(resolve=>{received=resolve;});
 window.fetch=async(path,options={})=>{
  const response=await post(path,options);
  if(options.method==='POST' && new URLSearchParams(options.body).get('action')==='approve-plan')
   received(response.status);
  return response;
 };
 buttons().find(button=>button.textContent==='Queue these items').click();
 check(current().innerText.includes('Queue these items runs.'),'The status must use the new label.');
 check(await reply===202,'The server must hold the unfinished approval.');
 check(buttons().length===2 && buttons().every(button=>button.disabled),'Both buttons must stay disabled.');
 check(!current().innerText.includes('Press Queue these items again.'),'The page must not request a second press.');
 check(window.approvals[1].get('words')==='Add to queue','The new label must send the stored value.');
""")
            _ = the_list.update(MORTY.id, plan.id, {"title": "Prepare the final build"}, source="morty")
            self.studio_review_check(r"""
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>row(1).innerText.includes('Prepare the final build'));
 const detail=()=>recordDetails(row(2));
 const checkPending=()=>{
  check(detail().innerText.includes('Queue these items runs.'),'The status must show the open approval.');
  check(detail().querySelectorAll('[value="approve-plan"]:disabled').length===2,
        'Both buttons must stay disabled.');
 };
 checkPending();
 const form=detail().querySelector('[data-feedback-form]');
 const running=form.querySelector('[data-plan-running]'),notice=form.querySelector('[data-send-status]');
 const styles=element=>{const {color,fontSize,marginLeft}=getComputedStyle(element);return [color,fontSize,marginLeft].join();};
 check(notice.hidden && !notice.textContent,'The send status must stay empty while only the approval runs.');
 form.elements.words.value='Check the release notes.';
 form.elements.words.dispatchEvent(new Event('input',{bubbles:true}));
 const save=window.fetch;
 window.fetch=async(path,options)=>options?.method==='POST' && new URLSearchParams(options.body).get('action')==='tell'
  ? new Response(JSON.stringify({reason:'The words are refused.'}),{status:400,headers:{'Content-Type':'application/json'}})
  : save(path,options);
 form.querySelector('[value="tell"]').click();
 await until(()=>!form.dataset.sending && !notice.hidden);
 check(notice.innerText.startsWith('The words are refused. Your words were not sent.'),'The refusal of Tell must stay visible.');
 check(styles(running)===styles(notice),'Both texts must have one style.');
 checkPending();
 window.fetch=save;
 const post=window.fetch;
 let delivered=false;
 window.fetch=async(path,options)=>{
  const response=await post(path,options);
  // The server answers this read only after the delivery ends.
  if(String(path).includes('words-status=1')) delivered=true;
  return response;
 };
 form.querySelector('[value="tell"]').click();
 check(form.dataset.sending,'Tell must submit the words.');
 await until(()=>!form.dataset.sending);
 await until(()=>delivered);
 checkPending();
""")
            note, = the_list.feedback_requests(list_records.load(MORTY.id, retry.id)).values()
            self.assertEqual((note.words, note.state), ("Check the release notes.", "sent"))
            busy.close()
            self.studio_review_check(r"""
 const current=()=>recordDetails(row(2));
 await until(()=>current().querySelector('[data-plan-number="8"] td:nth-child(3)')?.textContent==='Rank 2');
 check(!current().innerText.includes('Queue these items runs.'),'The completed status must replace the pending status.');
 check(current().querySelector('[data-plan-items] th:nth-child(3)').textContent===
       'Result of Queue these items, 13:00 EST','The heading must use the new label.');
 const items=[...current().querySelector('[data-plan-items] table').tBodies[0].rows];
 check(items.some(tr=>tr.textContent.includes('Prepare') && tr.cells[2]?.textContent==='Rank 1'),
       'The first item must keep its place.');
 check(items.some(tr=>tr.textContent.includes('Publish') && tr.cells[2]?.textContent==='Rank 2'),
       'The server must add the second item.');
 check(window.approvals.length===2,'Each Plan needs only one press.');
""")
            pending = self.add("Check the build", ItemState.NEW, item_type=ItemType.PLAN)
            _ = the_list.reserve_numbers(MORTY.id, 1)
            _ = self.document(pending, line(10, "Check the package", owner=OWNER.name))
            busy.enter_context(busy_item(10))
            self.open_studio_review_fixture(origin, "?show=all")
            with patch.object(send_hold, "result_wait", return_value=0):
                self.studio_review_check(r"""
 const detail=await openRow(row(9));
 const send=window.fetch.bind(window);
 let received;
 const reply=new Promise(resolve=>{received=resolve;});
 window.fetch=async(path,options={})=>{
  const response=await send(path,options);
  if(options.method==='POST' && new URLSearchParams(options.body).get('action')==='approve-plan'){
   const held=await response.clone().json();
   sessionStorage.setItem('plan-hold',held.hold);
   received(response.status);
  }
  return response;
 };
 detail.querySelector('[data-choice="Work on now"]').click();
 check(await reply===202,'The server keeps the press.');
""")
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(r"""
 const detail=await openRow(row(9));
 const buttons=[...detail.querySelectorAll('[value="approve-plan"]')];
 check(detail.innerText.includes('Work on now runs.'),'The reload must show the pending press.');
 check(buttons.length===2 && buttons.every(button=>button.disabled),'A reload must keep both buttons disabled.');
 check(detail.querySelector('[value="remove"]:enabled'),'Close item must stay available.');
 check(detail.querySelector('[data-feedback-form] textarea:enabled'),'The text box must stay available.');
""")
            _ = the_list.update(MORTY.id, pending.id, {"title": "Check the finished build"}, source="morty")
            self.studio_review_check(r"""
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>row(9).innerText.includes('Check the finished build'));
 const detail=await readyDetail(row(9));
 check(detail.innerText.includes('Work on now runs.'),'A refresh must keep the pending status.');
 check(detail.querySelectorAll('[value="approve-plan"]:disabled').length===2,
       'A refresh must keep both buttons disabled.');
""")
            busy.close()
            self.studio_review_check(r"""
 const answer=await fetch('/send-hold/'+sessionStorage.getItem('plan-hold'));
 // The page reads the result again after a reload and can confirm it first.
 check(answer.status===200 || answer.headers.get('X-Send-Hold-Outcome')==='confirmed','The stored press must complete.');
 sessionStorage.removeItem('plan-hold');
 document.dispatchEvent(new Event('visibilitychange'));
 const detail=()=>recordDetails(row(9));
 await until(()=>detail()?.querySelector('[data-plan-number="10"] td:nth-child(3)')?.textContent==='Started');
 check(!detail().innerText.includes('Work on now runs.'),'The refresh must clear the pending status.');
""")
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(r"""
 const detail=await openRow(row(1));
 check(detail.querySelectorAll('[data-plan-items] th').length===3,'The result column must survive a reload.');
 check(detail.querySelector('[data-plan-number="4"] td:nth-child(3)').textContent==='Rank 1. After #3 Draft',
       'The page must keep the original rank.');
 const done=await openRow(row(9));
 check(done.querySelector('[data-plan-number="10"] td:nth-child(3)').textContent==='Started',
       'The page must keep the result of the open press after it completes.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_held_approval_stays_open_in_new_and_refreshes_the_changed_document(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=10\n")
        plan = self.add("Prepare the release", ItemState.NEW, item_type=ItemType.PLAN)
        _ = self.member(plan, ItemState.QUEUED)
        outside = self.add("Existing work", item_type=ItemType.BUG)
        _ = the_list.reserve_numbers(MORTY.id, 1)
        text = line(outside.number, outside.title, owner=OWNER.name) + line(4, "Publish", owner=OTHER.name)
        path = self.document(plan, text)
        with (deliveries(), patch.object(send_hold, "RELEASE_GRACE_SECONDS", 0.0),
              self.studio_review_server() as origin):
            self.open_studio_review_fixture(origin, "?show=new")
            self.studio_review_check(r"""
 const detail=await openRow(row(1));
 const table=detail.querySelector('[data-plan-items] table');
 check(getComputedStyle(table.tBodies[0].rows[0].cells[1]).textAlign==='left','The State cell must align left.');
 const link=getComputedStyle(table.tBodies[0].rows[0].cells[0].querySelector('a'));
 check(link.fontSize===getComputedStyle(table.tBodies[0].rows[0].cells[0]).fontSize && link.textDecorationLine==='none',
  'An item number must match the size of its title and show no line below it.');
""")
            admission.prepare()
            admission.write(admission.StopRecord("test", admission.StopState.STOPPED, self.root / "backup"))
            try:
                with patch.object(send_hold, "result_wait", return_value=0.1):
                    self.studio_review_check(r"""
 const send=window.fetch.bind(window);
 let received,reads=0,lost=0;
 const reply=new Promise(resolve=>{received=resolve;});
 window.fetch=async(url,options={})=>{
  const approval=options.method==='POST' && new URLSearchParams(options.body).get('action')==='approve-plan';
  if(approval) check(!new Headers(options.headers).has('X-Undo-Hold'),'A Plan press must have no Undo time.');
  if(approval && !lost){lost++;throw new TypeError('The request is lost.');}
  if(String(url).includes('/send-hold/')) reads++;
  const response=await send(url,options);
  if(approval) received(response.status);
  return response;
 };
 const button=()=>recordDetails(row(1)).querySelector('[data-choice="Work on now"]');
 button().click();
 check(await reply===202,'The page must send a lost press again, and the List stop must hold it.');
 check(lost===1 && button().disabled,'One press must be sufficient.');
 check(!recordDetails(row(1)).innerText.includes('Save not confirmed'),'A lost press must not ask for a second press.');
 reads=0;
 await new Promise(resolve=>setTimeout(resolve,1500));
 check(reads<=3,'A pending approval must read its result about one time each second, not '+reads+' times.');
""")
            finally:
                admission.write(admission.StopRecord("test", admission.StopState.RELEASED, self.root / "backup"))
            self.studio_review_check(r"""
 const table=()=>recordDetails(row(1)).querySelector('[data-plan-items] table');
 const result=number=>table()?.tBodies[0].querySelector('[data-plan-number="'+number+'"]');
 await until(()=>result(4)?.cells[2]?.textContent==='Started');
 const outside=result(3);
 check(outside.cells[0].querySelector('a[href]')?.textContent==='#3' &&
       outside.cells[1].querySelector('.list-state')?.textContent==='Working' &&
       outside.cells[2].textContent==='No change','The existing item must show its link, state and result.');
 check([...table().tBodies[0].rows].every(tr=>getComputedStyle(tr.cells[2]).textAlign==='left'),
       'The Result cells must align left.');
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>row(4)?.dataset.state==='Working');
 const selected=document.querySelector('[data-filter-row="show"] [aria-pressed="true"]');
 check(selected.dataset.filterValue==='new' &&
       recordIsOpen(row(1)) && row(1).getClientRects().length && result(4)?.cells[2]?.textContent==='Started',
       'The refresh must keep the Plan open with its result in New.');
 check(!recordDetails(row(1)).querySelector('[value="approve-plan"]'),'The current revision has approval.');
""")
            _ = path.write_text(text + line(5, "Check the release", owner=OTHER.name), encoding="utf-8")
            self.studio_review_check(r"""
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>recordDetails(row(1)).querySelectorAll('[value="approve-plan"]:enabled').length===2);
 check(recordIsOpen(row(1)),'A document change must restore both buttons in the open Plan.');
 const item=row(1),cell=item.querySelector('.list-row [data-label="State"]');
 check(cell.textContent.includes('0 of 3 closed'),'The Plan must show its count before Close item.');
 const send=window.fetch.bind(window);
 let release,received;
 const hold=new Promise(resolve=>{release=resolve;});
 const saved=new Promise(resolve=>{received=resolve;});
 window.fetch=async(url,options={})=>{
  if(!options.method && new URL(url,location.href).pathname===location.pathname) await hold;
  const response=await send(url,options);
  if(options.method==='POST' && new URLSearchParams(options.body).get('action')==='remove')
   received(await response.clone().json());
  return response;
 };
 // Close item saves at once here. Only the Plan press needs the Undo setting.
 document.querySelector('[data-list]').dataset.undoEnabled='false';
 try{
  recordDetails(item).querySelector('[value="remove"]').click();
  check((await saved).item_state==='Closed','Close item must save the Closed state.');
  // The page reads the reply after this script does. The held reads prove that no refresh clears the count.
  await until(()=>!cell.textContent.includes('0 of 3 closed'),
   new Promise(resolve=>setTimeout(resolve,10000,'Close item must clear the count before a refresh.')));
 }finally{release();}
""")
