"""Check the Studio decisions in the existing List table."""
from __future__ import annotations

import io
import json
import runpy
from contextlib import redirect_stdout
import re
import shutil
import unittest
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode

from scripts.production import list_destination, list_exchange, list_records, staff, the_list
from scripts.review_links import change_page, go_ledger, list_page, needs_me_items, staff_names
from scripts.review_links.browser_test_support import firefox_probe_results
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY, NOW, OTHER, OWNER


class NeedsMeItemsTests(ListPageFixture):
    def request(self, number: int) -> list_records.Ask:
        return the_list.add_ask(MORTY.id, f"L{number}", kind=list_records.AskKind.APPROVAL, target=OWNER.id,
                                what="Publish the report.", why="The team needs the totals.",
                                config=False, requester=MORTY.id, source=MORTY.name)

    def mark(self, number: int) -> None:
        _ = the_list.update(MORTY.id, f"L{number}", {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                            "needs_me_sentence": "Check the totals."}, source=OTHER.name)

    def test_published_item_keeps_both_decisions_and_the_original_wait(self) -> None:
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=20)):
            _ = self.add("Report <totals>", number=5, owner=OTHER.id)
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=17)):
            self.mark(5)
        with patch.object(the_list, "now", return_value=NOW-timedelta(hours=3)):
            _ = self.request(5)
        _ = self.add("Ordinary task")
        page = list_page.render(self.root / "reviews", rows_from=list_page.StudioRows.PUBLISHED).decode()
        approval, sentence = (match.group() for match in re.finditer(r'<article class="stop-row wait-item".*?</article>', page, re.S))
        for row, who, age, outcome in ((approval, OWNER.name, "3 h", "continues the work"),
                                       (sentence, OTHER.name, "17 days", "reads your answer")):
            words = " ".join(re.sub(r"<[^>]+>", " ", row).split())
            self.assertIn("Report &lt;totals&gt; Your answer", words)
            self.assertIn(f"Item #5 Asked by {who} Waits {age} Then {who} {outcome}", words)
        self.assertIn("Publish the report. The team needs the totals.", approval)
        self.assertIn("Approved</button>", approval)
        self.assertIn("Check the totals.", sentence)
        self.assertIn("Answer</button>", sentence)
        self.assertIn('class="stop-waits old-request">17 days', sentence)
        self.assertNotIn('class="stop-waits old-request"', approval)
        self.assertEqual(page.count(' data-wait-cell>'), 1)

    def test_published_question_and_unpark_preview(self) -> None:
        item = self.add("Check the window", number=1, owner=OTHER.id)
        prompt = list_exchange.Exchange(list_exchange.Source.STAFF_QUESTION, f"question/{OWNER.id}/window.md",
            "initial", list_exchange.Direction.QUESTION_TO_NATE, "Which width?", NOW-timedelta(hours=7),
            OWNER.id, list_exchange.Nate.USER, list_exchange.QuestionWithoutAnswer.OPEN)
        with the_list.lock_exchange_source(prompt.source_key) as source:
            _ = the_list.file_exchanges(source, (prompt,), prompt.question,
                linked=list_destination.ListDestination(MORTY.id, item.number), owner=OWNER.id, members=staff.snapshot())
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=2)):
            marked = self.add("Check the edges", number=2, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _ = the_list.park(MORTY.id, marked.id, NOW + timedelta(days=2), source="nate")
        _ = self.add("Ordinary task", number=3)
        for sentence, count in (("", 1), (prompt.question, 1), ("Check the button too.", 2)):
            with self.subTest(sentence=sentence):
                if sentence:
                    _ = the_list.update(MORTY.id, item.id, {"marks": frozenset({list_records.ItemMark.NEEDS_ME}),
                                        "needs_me_sentence": sentence}, source=OTHER.name)
                page = list_page.render(self.root / "reviews", rows_from=list_page.StudioRows.PUBLISHED).decode()
                rows = {match[1]: match[2] for match in re.finditer(r'<tbody data-list-item[^>]*data-number="(\d+)"(.*?)</tbody>', page, re.S)}
                self.assertEqual(rows["1"].count('class="stop-row wait-item"'), count)
                question = rows["1"].split(' data-wait-cell>')[1].split('</article>')[0]
                words = " ".join(re.sub(r"<[^>]+>", " ", question).split())
                self.assertIn("Which width? Answer Ask a question", words)
                self.assertIn(f"Asked by {OWNER.name} Waits 7 h Then {OWNER.name} reads your answer", words)
                self.assertIn('data-needs-me="false" data-unpark-needs-me="true"', rows["2"])
                preview = " ".join(re.sub(r"<[^>]+>", " ", rows["2"]).split())
                self.assertIn("This item has no question text. Open it to read it. Open Ask a question", preview)
                self.assertIn("Waits 2 days", preview)
                self.assertNotIn("data-wait-cell", rows["3"])

    def choice(self, number: int) -> list_records.Ask:
        return the_list.add_ask(MORTY.id, f"L{number}", kind=list_records.AskKind.CHOICE, target=OWNER.id,
            what="Check the totals.", why="The report includes `Totals`.", config=False, requester=OWNER.id,
            source=OWNER.name, details=list_records.ChoiceDetails(("Keep", "Undo"), "The team updates the report."))

    def test_choice_delivery_replay_and_recovery(self) -> None:
        root = self.root / "reviews"
        item = self.add("Review totals", number=5)

        def press(ask: list_records.Ask, answer: str) -> str:
            token = list_page.signed_token(list_page.form_secret(root), MORTY.id, item.id, go_ledger.token_prefix(ask.ask_id))
            fields = dict(keeper=MORTY.id, id=item.id, ask=ask.ask_id, token=token, page="/console/list.html")
            if answer:
                fields["answer"] = answer
            return list_page.save_go(root, root, urlencode(fields), "192.0.2.2")[0]

        old = self.choice(5)
        the_list.withdraw_ask(MORTY.id, item.id, old.ask_id, "The report changed.", caller=OWNER)
        choice = self.choice(5)
        approval = self.request(5)
        for ask, value, reason in ((approval, "Keep", "Only a choice"), (choice, "", "Select an answer"),
                                   (choice, "Other", "Select an answer"), (old, "Keep", "This question changed")):
            with self.subTest(value=value, ask=ask.ask_id), self.assertRaisesRegex(ValueError, reason):
                _ = press(ask, value)
        receipt = press(choice, "Keep")
        self.assertEqual(press(choice, "Keep"), "")
        with self.assertRaisesRegex(ValueError, "You already answered Keep"):
            _ = press(choice, "Undo")
        self.assertFalse(go_ledger.check(root, receipt, OWNER.id)["ok"])
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO('[["Totals"]]')), redirect_stdout(output):
            _ = runpy.run_module("scripts.review_links.public_item_approvals", run_name="__main__")
        self.assertEqual(output.getvalue().strip(), "[]")
        with (patch.object(change_page, "send_to_staff", side_effect=OSError("offline")),
              patch.object(change_page, "alert_delivery_failures") as alert):
            self.assertIsInstance(list_page.deliver_go(root, receipt), change_page.FailedDelivery)
            self.assertEqual(alert.call_args.kwargs["title"], "List answer needs attention")
        saved = list_records.load(MORTY.id, item.id)
        self.assertIsInstance(saved.log[-1].what, list_records.GoNotDelivered)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            list_page.recover_goes(root)
            self.assertEqual(press(choice, "Keep"), "")
            list_page.recover_goes(root)
            _ = list_page.deliver_go(root, receipt)
            sent.assert_called_once()
            self.assertEqual(sent.call_args.args[0], OWNER.id)
            self.assertEqual(sent.call_args.args[2], "nate answered Keep on item 5.\nQuestion: Check the totals.")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox checks both choice forms.")
    def test_press_choice_in_row_and_card(self) -> None:
        root = self.root / "reviews"
        for number in (1, 2):
            _ = self.add("Review totals", number=number)
            self.mark(number)
            _ = self.choice(number)
        markup = self.render_card_fixture(root, include_counts=False).decode()

        def save(body: bytes) -> tuple[int, bytes]:
            _, state = list_page.save_go(root, root, body.decode(), "192.0.2.2")
            return 200, json.dumps(state or {}).encode()

        probe = r"""<script>
(async()=>{
 const send=window.fetch,results=[];
 try{
  document.querySelector('#filter-show-needs-me').click();
  let sent;
  window.fetch=(path,options)=>options?.method==='POST' ? (sent=send('/accounts',options)) : send(path,options);
  for(const n of [1,2]){
   const row=document.querySelector('tbody[data-number="'+n+'"]'),cell=row.querySelector('[data-wait-cell]');
   results.push(cell.querySelectorAll('.wait-item').length,cell.textContent.includes('The team updates the report.'));
   if(n===2) cell.querySelector('[data-wait-title]').click();
   const box=n===1 ? cell : row.querySelector('[data-ask]');
   const button=box.querySelector(n===1?'button.primary':'button[value="Undo"]');
   results.push(button.textContent);
   button.click();
   await sent;
  }
 }catch(error){results.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(results)});
})();
</script>"""
        self.assertEqual(firefox_probe_results(markup.replace("</body>", probe+"</body>").encode(),
                                               window_size=(1300, 1000), post_page=save),
                         [[1, True, "Keep", 1, True, "Undo"]])
        for identity, answer in (("L1", "Keep"), ("L2", "Undo")):
            ask, = list_records.load(MORTY.id, identity).asks
            self.assertEqual(ask.status, list_records.ChoiceAnswered(NOW, ask.go_id, answer))

    def test_missing_record_keeps_the_open_control(self) -> None:
        item = self.add("Read the request", marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        row, = the_list.list_projections().rows
        (list_records.folder(MORTY.id) / f"{item.id}.md").unlink()
        names = staff_names.StaffNames(staff.snapshot())
        decision, = needs_me_items.decisions(MORTY.id, row.studio.display, names)
        self.assertIsInstance(decision, needs_me_items.MissingQuestionText)
        _, markup = needs_me_items.render(MORTY.id, row.studio.display, names, NOW, approval=str,
            owner_name=str, text=list_page.item_text_html)
        words = " ".join(re.sub(r"<[^>]+>", " ", markup).split())
        self.assertIn("This item has no question text. Open it to read it. Open Ask a question", words)
        self.assertIn("Waits Not recorded", words)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox checks the List controls.")
    def test_filter_order_approval_retry_and_answer_focus(self) -> None:
        root = self.root / "reviews"
        _ = self.add("Review totals", number=1)
        _ = self.add("Publish report", number=2)
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=4)):
            self.mark(1)
        ask = self.request(2)
        markup = self.render_card_fixture(root, include_counts=False).decode()
        requests: list[bytes] = []

        def save(body: bytes) -> tuple[int, bytes]:
            requests.append(body)
            if len(requests) == 1:
                return 400, b'{"reason":"Save refused."}'
            receipt, state = list_page.save_go(root, root, body.decode(), "192.0.2.2")
            return 200, json.dumps({"go_id": receipt, **(state or {})}).encode()

        probe = r"""<script>
(async()=>{
 const failures=[],send=window.fetch,check=(ok,message)=>{if(!ok) failures.push(message);};
 const shown=node=>node.getClientRects().length>0;
 const until=test=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(ready);
  const guard=setTimeout(()=>{observer.disconnect();reject(new Error('No update for '+test));},5000);
  function ready(){if(test()){clearTimeout(guard);observer.disconnect();resolve();}}
  observer.observe(document.body,{subtree:true,attributes:true,childList:true});
  ready();
 });
 try{
  const table=document.querySelector('table[aria-label="The List"]');
  const order=()=>[...table.tBodies].filter(shown).map(row=>row.dataset.number).join();
  const sort=document.querySelector('[data-sort="0"]');
  sort.click();
  if(order()==='1,2') sort.click();
  check(order()==='2,1','Sort All by descending number.');
  const original=order(),row=table.querySelector('[data-number="2"]');
  const cell=row.querySelector('[data-wait-cell]'),number=row.querySelector('.list-toggle');
  check(shown(number) && !shown(cell) && shown(table.tHead),'All must show ordinary cells.');
  document.querySelector('#filter-show-needs-me').click();
  check(!shown(number) && shown(cell) && !shown(table.tHead),'Needs me must show wide cells.');
  check(order()==='1,2','Oldest wait first: '+order());
  document.querySelector('#filter-show-all').click();
  check(order()===original && shown(number) && !shown(cell),'All must restore the original order.');
  document.querySelector('#filter-show-needs-me').click();
  const title=cell.querySelector('[data-wait-title]');
  title.click();
  check(recordIsOpen(row),'Open the item with its title.');
  title.click();
  check(!recordIsOpen(row),'Close the item with its title.');
  const form=cell.querySelector('form'),card=row.querySelector('[data-detail] [data-go-form]');
  const fields=node=>new URLSearchParams(new FormData(node)).toString();
  check(form.action===card.action && fields(form)===fields(card),'The two forms must sign the same fields.');
  const button=form.querySelector('button'),alert=cell.querySelector('[role=alert]');
  let sent;
  window.fetch=(path,options)=>{
   if(options?.method!=='POST') return send(path,options);
   check(path===form.action,'Wrong approval path.');
   sent=send('/accounts',options);
   return sent;
  };
  button.click();
  check(!button.isConnected && !recordIsOpen(row),'The press must remove the decision without opening its card.');
  await sent;
  await until(()=>!alert.hidden);
  await until(()=>!row.classList.contains('record-motion-source'));
  check(shown(button) && alert.textContent.includes('Save refused.'),'Restore the approval and its error: '+alert.textContent+' '+shown(button));
  button.click();
  await sent;
  await until(()=>!row.hasAttribute('data-send-held'));
  await until(()=>!row.classList.contains('record-motion-source'));
  check(!shown(row),'A saved approval must leave Needs me.');
  table.querySelector('[data-wait-answer]').click();
  await until(()=>document.querySelector('[data-list-linked-overlay] textarea[name=words]'));
  check(document.activeElement.matches('[data-list-linked-overlay] textarea[name=words]'),'Answer must focus the answer box.');
 }catch(error){failures.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertIn(f'action="{go_ledger.GO_PATH}" data-go-form', markup)
        self.assertEqual(firefox_probe_results(markup.replace("</body>", probe+"</body>").encode(),
                                               window_size=(1300, 1000), post_page=save), [[]])
        self.assertEqual(len(requests), 2)
        self.assertEqual(parse_qs(requests[-1].decode())["ask"], [ask.ask_id])
        saved, = list_records.load(MORTY.id, "L2").asks
        self.assertIs(saved.state, list_records.GoState.GIVEN)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks question controls and the refreshed List.")
    def test_question_focus_and_refresh_under_needs_me(self) -> None:
        _ = self.studio_team_question()
        _ = self.add("Check totals", number=2)
        with patch.object(the_list, "now", return_value=NOW-timedelta(days=4)):
            self.mark(2)
        _ = self.add("Read the notes", number=3, marks=frozenset({list_records.ItemMark.NEEDS_ME}))
        _ = self.add("Start the report", number=4)
        _ = the_list.add_ask(MORTY.id, "L4", kind=list_records.AskKind.GO, target=OWNER.id,
                             what="Start the report.", why="The meeting needs it.", config=False,
                             requester=MORTY.id, source=MORTY.name)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(r"""
 const deadline=message=>new Promise(resolve=>setTimeout(()=>resolve(message),5000));
 const order=()=>[...document.querySelectorAll('.list-table tbody[data-list-item]:not([hidden])')].map(r=>r.dataset.number).join();
 window.firstOrder=order();
 document.querySelector('#filter-show-needs-me').click();
 await paint();
 check(order()!==window.firstOrder,'Needs me orders the waits separately.');
 const stop=()=>document.querySelector('[data-stops-now] [data-go-box-form="go"]');
 await until(stop, deadline('Missing Go request.'));
 const waits=()=>document.querySelector('[data-waits-count]').textContent;
 check(waits()==='3','The heading counts the three wide items once.');
 const go=stop().closest('article'),item=row(1).querySelector('.wait-item');
 const style=node=>{
  const s=getComputedStyle(node);
  return [s.fontSize,s.fontWeight,s.lineHeight,s.padding,node.getBoundingClientRect().height].join();
 };
 for(const selector of ['.stop-controls button.primary','.stop-controls a','.stop-number a']){
  const expected=style(go.querySelector(selector)),actual=style(item.querySelector(selector));
  check(expected===actual,'Different control sizes for '+selector+' '+expected+' vs '+actual);
 }
 row(3).querySelector('[data-wait-open]').click();
 await until(()=>dialog.open,deadline('No dialog.'));
 check(dialog.textContent.includes('Read the notes'),'Open shows the marked item.');
 close();
 item.querySelector('[data-wait-answer]').click();
 await until(()=>dialog.querySelector('[data-studio-question-card] textarea'),deadline('No question field.'));
 check(document.activeElement.matches('[data-studio-question-card] textarea'),'Answer focuses the question field.');
 close();
""")
            _ = self.request(1)
            self.studio_review_check(r"""
 dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 await until(()=>row(1)?.querySelector('[data-wait-cell] [data-go-form]'),
             new Promise(resolve=>setTimeout(()=>resolve('The refresh missed the approval.'),5000)));
 const decisions=row(1).querySelectorAll('.wait-item');
 check(decisions.length===2 && decisions[0].textContent.includes('Approved') &&
  decisions[1].textContent.includes('Which layout should the Review page use?'),'Show the approval before the question.');
 check(document.querySelector('[data-waits-count]').textContent==='3','Two decisions still count as one item.');
 document.querySelector('#filter-show-all').click();
 await paint();
 const order=[...document.querySelectorAll('.list-table tbody[data-list-item]:not([hidden])')].map(r=>r.dataset.number).join();
 check(order===window.firstOrder,'Restore All after the refresh. '+order+' vs '+window.firstOrder);
""")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks simultaneous approvals.")
    def test_approval_forms_share_pending_and_saved_answers(self) -> None:
        for number in range(1, 4):
            _ = self.add(f"Report {number}", number=number)
            with patch.object(the_list, "now", return_value=NOW-timedelta(days=number)):
                _ = self.request(number)
        _ = self.request(1)
        self.mark(3)
        self.browser_action_sequence(r"""
 show('needs-me');
 const wide=()=>[...row.querySelectorAll('.wait-item [data-go-form] button')];
 const card=()=>[...recordDetails(row).querySelectorAll('[data-go-form] button')];
 const usable=button=>button.isConnected && !button.disabled && !button.closest('[hidden]');
 const visible=node=>Boolean(node?.getClientRects().length);
 const words=form.elements.words;
 words.value='Keep this draft.';words.dispatchEvent(new Event('input'));
 const first=wide()[0],copy=card()[0];
 first.click();
 check(!usable(copy),'The card cannot send a pending wide approval.');
 finishPost({reason:'Try again.'});await flush();
 check(usable(first) && usable(copy),'Both forms return after refusal.');
 copy.click();
 check(!usable(first),'The wide row cannot send a pending card approval.');
 check(requests.at(-1).get('words')==='Keep this draft.','Send the visible words from the card.');
 finishPost({reason:'Card refused.'});await flush();
 check(usable(first) && usable(copy),'Both forms return after the card refusal.');
 row.querySelector('[data-wait-title]').click();await flush();
 first.click();
 check(!requests.at(-1).get('words'),'The wide row must not send the hidden draft.');
 const accept=finishPost;
 const last=wide().at(-1);
 last.click();
 const refuse=finishPost;
 accept({open_ask:'true',needs_me:'true'});await flush();
 refuse({reason:'Second refused.'});await flush();
 check(visible(last) && last.closest('article').innerText.includes('Second refused.'),'Show the second refusal.');
 check(!usable(first) && !usable(copy),'The saved approval stays unavailable.');
 row.querySelector('[data-wait-title]').click();await flush();
 check(recordDetails(row).querySelector('textarea[name=words]').value==='Keep this draft.','Keep the closed draft.');
 row.querySelector('[data-wait-title]').click();await flush();
 last.click();show('all');
 finishPost({reason:'Choice expired.'});await flush();
 check(document.body.innerText.includes('Choice expired.'),'Show the refusal after All.');
 show('needs-me');
 const oldest=document.querySelector('[data-number="3"] .wait-item button[type=submit]');
 oldest.focus();oldest.click();
 finishPost({needs_me:'false',open_ask:'false'});await flush();
 check(document.querySelector('[data-number="3"]').hidden,'The approval that clears the mark removes the sentence.');
 check(document.activeElement===document.querySelector('[data-number="2"] [data-wait-title]'),'Focus the next oldest wait.');
 const second=document.querySelector('[data-number="2"]');
 second.querySelector('.wait-item button[type=submit]').click();
 finishPost({detail_unavailable:true});await flush();
 check(second.hidden && !visible(second.querySelector('.list-toggle')),'A saved approval without detail leaves Needs me.');
""", add_item=False, reduced_motion=True)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome checks the order and the visible controls.")
    def test_waiting_search_order_and_focus(self) -> None:
        for number in range(1, 25):
            _ = self.add(f"Report {number}", number=number)
            with patch.object(the_list, "now", return_value=NOW-timedelta(days=number)):
                self.mark(number)
        self.browser_action_sequence(r"""
 show('needs-me');
 form.elements.words.focus();
 form.elements.words.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
 await flush();
 check(document.activeElement===row.querySelector('[data-wait-title]'),'Escape must focus the visible title.');
 const table=row.parentElement,search=document.getElementById('list-search');
 const change=value=>{
  search.value=value;search.dispatchEvent(new CustomEvent('filterchange',{detail:value}));
 };
 scrollTo(0,0);await flush();
 const observer=new MutationObserver(()=>{});
 observer.observe(table,{childList:true});
 change('Report');
 check(!observer.takeRecords().some(record=>[...record.removedNodes].some(node=>node.matches?.('tbody'))),
       'Do not move rows for the same matches.');
 observer.disconnect();
 const first=table.querySelector('tbody:not([hidden])');
 check(first.dataset.number==='24' && first.querySelector('[data-wait-title] mark')?.textContent==='Report',
       'Mark the first visible title.');
 change('#24');
 check(first.querySelector('.stop-number mark')?.textContent.includes('24'),'Mark the visible number.');
 change('');
 for(const selector of ['[data-wait-title]','[data-wait-answer]']){
  const current=()=>document.querySelector('[data-number="2"] '+selector);
  const previous=current();
  previous.focus();
  refreshMarkup=listSnapshot();
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
  await flush();await flush();
  check(previous!==current() && document.activeElement===current(),'Refresh must restore '+selector);
 }
""", add_item=False, reduced_motion=True, window_size=(1200, 640))
