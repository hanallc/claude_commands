"""Check Plan rows, open items and approval results in a private List."""

import hashlib
import html
import json
import re
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.lib import conf
from scripts.list_stop import admission
from scripts.production import list_records, list_settings, plan_approval, plan_document, staff, the_list, workflow
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem
from scripts.production.test_plan_approval import line
from scripts.production.test_workflow import with_words
from scripts.review_links import change_page, list_page, plan_panel, send_hold
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, OTHER, OWNER, load_tests as load_tests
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
        words = plan_panel.results(approval, {}, staff.snapshot(), lambda item: item.title,
                                   complete=False, definition=workflow.read())
        self.assertEqual(words[3], "Waiting")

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
        result = plan_approval.approve(MORTY.id, plan.id, changed, "Add to queue", "b" * 32)
        self.assertFalse(result.approved)
        self.assertEqual(self.detail(plan).count('value="approve-plan"'), 2)
        closed = the_list.close(MORTY.id, plan.id, "Finished.", source="nate")
        status = change_page.DeliveryStatus(self.root / "reviews")
        self.assertEqual(list_page.action_state(MORTY.id, closed, status=status).get("plan_count"), "")
        self.assertNotIn('value="approve-plan"', self.detail(plan))
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.OLD)
        self.assertNotIn("plan_count", list_page.action_state(MORTY.id, closed, status=status))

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
    def test_approval_keeps_the_draft_and_results_and_retries_the_same_request(self) -> None:
        config = conf.path("workflow")
        labels = with_words(config.read_text(encoding="utf-8"), {"buttons.add_to_queue": "Queue these items"})
        _ = config.write_text(labels, encoding="utf-8")
        plan = self.add("Prepare the build", ItemState.NEW, item_type=ItemType.PLAN)
        retry = self.add("Publish the build", ItemState.NEW, item_type=ItemType.PLAN)
        _ = the_list.reserve_numbers(MORTY.id, 5)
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
 check(panel().querySelector('th:nth-child(3)').textContent==='Result of Work on now, Nov 16 13:00 EST',
       'The result heading must show the action, local time and zone.');
 const results=()=>[...panel().querySelector('table').tBodies[0].rows].map(tr=>tr.cells[2]?.textContent).join('|');
 check(results()==='Started|Rank 1. After item 3|No owner|Started','The four results must match the items.');
 check(recordIsOpen(row(1)) && recordDetails(row(1)).querySelector('[data-feedback-form] textarea').value===
       'Keep these notes.','Approval must keep the item open and preserve the words.');
""")
            _ = the_list.update(MORTY.id, "L4", {"title": "Review the draft"}, source="morty")
            self.studio_review_check(r"""
 const panel=()=>recordDetails(row(1)).querySelector('[data-plan-items]');
 document.dispatchEvent(new Event('visibilitychange'));
 await until(()=>panel()?.textContent.includes('Review the draft'));
 check(recordIsOpen(row(1)) && panel().querySelector('table').tBodies[0].rows[1].cells[2]?.textContent===
       'Rank 1. After item 3','The result must stay after a member changes.');
 const detail=await openRow(row(2));
 const queue=()=>[...recordDetails(row(2)).querySelectorAll('button[value="approve-plan"]')]
  .find(button=>button.textContent==='Queue these items');
 queue().click();
 const current=()=>recordDetails(row(2));
 await until(()=>current().innerText.includes('1 line failed. Press Queue these items again.'));
 check(current().querySelector('[data-plan-items] th:nth-child(3)').textContent===
       'Result of Queue these items, Nov 16 13:00 EST','The heading must use the new label.');
 const lines=[...current().querySelector('[data-plan-items] table').tBodies[0].rows];
 check(lines.some(tr=>tr.textContent.includes('Prepare') && tr.cells[2]?.textContent==='Rank 1'),
       'The successful line must keep its place.');
 check(lines.some(tr=>tr.textContent.includes('Publish') && tr.cells[2]?.textContent==='L8: the number is not reserved'),
       'The failed line must show its title and the error.');
 check(current().querySelectorAll('button[value="approve-plan"]:enabled').length===2,
       'Both buttons must allow a retry.');
 check(window.approvals[1].get('words')==='Add to queue','The new label must send the stored value.');
""")
            _ = the_list.reserve_numbers(MORTY.id, 1)
            self.studio_review_check(r"""
 const detail=()=>recordDetails(row(2));
 detail().querySelector('[data-choice="Add to queue"]').click();
 await until(()=>[...detail().querySelector('[data-plan-items] table').tBodies[0].rows]
  .some(tr=>tr.textContent.includes('Publish') && tr.cells[2]?.textContent==='Rank 2'));
 check(window.approvals.length===3 && window.approvals[1].toString()===window.approvals[2].toString(),
       'The retry must send the same signed request.');
""")
            self.open_studio_review_fixture(origin, "?show=all")
            self.studio_review_check(r"""
 const detail=await openRow(row(1));
 check(detail.querySelectorAll('[data-plan-items] th').length===2,'A page load must clear the result column.');
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for this browser test")
    def test_held_approval_stays_open_in_new_and_refreshes_the_changed_document(self) -> None:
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
 let received;
 const reply=new Promise(resolve=>{received=resolve;});
 window.fetch=async(url,options={})=>{
  const response=await send(url,options);
  if(options.method==='POST' && new URLSearchParams(options.body).get('action')==='approve-plan')
   received(response.status);
  return response;
 };
 recordDetails(row(1)).querySelector('[data-choice="Work on now"]').click();
 check(await reply===202,'The List stop must hold the approval.');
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
 check(cell.textContent.includes('0 of 2 closed'),'The Plan must show its count before Close item.');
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
 try{
  recordDetails(item).querySelector('[value="remove"]').click();
  check((await saved).item_state==='Closed','Close item must save the Closed state.');
  await paint();
  check(!cell.textContent.includes('0 of 2 closed'),'Close item must clear the count before a refresh.');
 }finally{release();}
""")
