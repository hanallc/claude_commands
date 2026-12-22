"""Check the Studio decisions in the existing List table."""
from __future__ import annotations

import json
import re
import shutil
import unittest
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs

from scripts.production import list_records, the_list
from scripts.review_links import go_ledger, list_page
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
        approval, sentence = (match.group() for match in re.finditer(r'<article class="wait-item".*?</article>', page, re.S))
        for row, who, age, outcome in ((approval, OWNER.name, "3 h", "continues the work"),
                                       (sentence, OTHER.name, "17 days", "reads your answer")):
            words = " ".join(re.sub(r"<[^>]+>", " ", row).split())
            self.assertIn("Report &lt;totals&gt; Your answer", words)
            self.assertIn(f"Item #5 Asked by {who} Waits {age} Then {who} {outcome}", words)
        self.assertIn("Publish the report. The team needs the totals.", approval)
        self.assertIn("Approved</button>", approval)
        self.assertIn("Check the totals.", sentence)
        self.assertIn("Answer</button>", sentence)
        self.assertIn('class="old">17 days', sentence)
        self.assertNotIn('class="old"', approval)
        self.assertEqual(page.count(' data-wait-cell>'), 1)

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
