"""Check linked selections with the shared table and the Review callbacks."""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Literal, cast

from scripts.review_links import console, record_table, review_page
from scripts.review_links.browser_test_support import firefox_probe_results


def save_notice_failures(page: bytes, action: Literal['works', 'remove']) -> list[list[str]]:
    """Check the status region during sequential and overlapping saves."""
    setup = b'''<script>
const realFetch=fetch;
const lostReplies=new Map();
let finishPost;
window.setInterval=()=>0;
window.fetch=(path,options={})=>{
 if(String(path).endsWith('/confirm')) return Promise.resolve(Response.json({}));
 if(path===REVIEW_SAVE_FAILURE) return Promise.resolve(Response.json({outcome:'pending'}));
 if(options.method!=='POST'){
  if(new URL(path,location.href).searchParams.has('item-state')){
   return Promise.resolve({ok:true,json:async()=>({item_state:'Working',parked:'false',unread:'true'})});
  }
  return new Promise(()=>{});
 }
 const request=new Headers(options.headers).get('X-Undo-Request');
 if(lostReplies.has(request)){
  const reason=lostReplies.get(request);
  lostReplies.delete(request);
  return Promise.resolve(Response.json({reason},{status:400}));
 }
 return new Promise((resolve,reject)=>{
  finishPost=(reason,refused)=>{
   if(refused) resolve(Response.json({reason},{status:400}));
   else if(reason){
    lostReplies.set(request,reason);
    reject(new Error(reason));
   }else resolve(Response.json({
    answer:'works',request:'a'.repeat(32),token:'b'.repeat(64),item_state:'Closed',words_saved:false
   }));
  };
 });
};
</script>'''.replace(b'REVIEW_SAVE_FAILURE', json.dumps(review_page.SAVE_FAILURE_PATH).encode())
    probe = r'''<script>
(async()=>{
 const reloadKey='save-notice-reload';
 const status=document.querySelector('[data-hidden-action-status]');
 const action=ACTION;
 let failures=[];
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 // Review shows the reason of its latest action. The List shows the reason of each failed item action.
 const reasons=new Map();
 const shown=()=>{
  const text=[...reasons.values()].join(' ');
  return status.hidden===!text && status.textContent===text;
 };
 if(sessionStorage.getItem(reloadKey)){
  failures=JSON.parse(sessionStorage.getItem(reloadKey));
  sessionStorage.removeItem(reloadKey);
  if(action==='remove'){
   const number=sessionStorage.getItem('refused-item');
   sessionStorage.removeItem('refused-item');
   reasons.set(number,'Item '+number+': Fixture failure before reload');
   check(shown(),'Only the last refusal must show once. Got '+status.textContent);
  }else check(shown(),'reload clears each failure');
 }else try{
  const expirations=[];
  if(action==='remove'){
   const later=window.setTimeout;
   window.setTimeout=(run,ms,...args)=>{
    if(ms===5000){expirations.push(run);return;}
    return later(run,ms,...args);
   };
   document.getElementById('filter-show-working').click();
  }
  const [first,second,third,older,newer,next,reload,anchor]=document.querySelectorAll('[data-list-item]');
  const liveRow=row=>document.querySelector('[data-list-item][data-key="'+CSS.escape(row.dataset.key)+'"]');
  const open=row=>{
   row=liveRow(row);
   if(!recordIsOpen(row)) row.querySelector('.list-toggle').click();
   return row;
  };
  const startSave=async row=>{
   const animations=[...document.querySelectorAll('[data-record-motion]')].flatMap(node=>node.getAnimations({subtree:true}));
   for(const animation of animations) animation.finish();
   await Promise.allSettled(animations.map(animation=>animation.finished));
   row=open(row);
   const form=action==='works' ? await readyReviewCard(row) : recordDetails(row).querySelector('[data-feedback-form]');
   const settled=new Promise(resolve=>{
    const observe=new MutationObserver(()=>{
     if(!form.dataset.sending){observe.disconnect();resolve();}
    });
    observe.observe(form,{attributes:true,attributeFilter:['data-sending']});
   });
   finishPost=undefined;
   form.requestSubmit(form.querySelector('button[value="'+action+'"]'));
   if(!finishPost) throw new Error('The save did not start.');
   if(action==='works') reasons.clear();
   else reasons.delete(row.dataset.key);
   check(shown(),'a save clears its old notice at submission');
   const finish=finishPost;
   return {row,form,finish:async (reason,refused=false)=>{finish(reason,refused);await settled;}};
  };
  const save=async(row,reason='',refused=false)=>{
   const save=await startSave(row);
   row=save.row;
   if(!reason){
    const duration=Number(document.querySelector('[data-review],[data-list]').dataset.cardFadeOutMs);
    const motion=row.nextElementSibling ?? [...document.querySelectorAll('[data-record-motion]')].find(
     node=>node.querySelector('.list-toggle').textContent===row.querySelector('.list-toggle').textContent);
    check(row.hidden && motion?.matches('[data-record-motion]') &&
      motion.getAnimations({subtree:true}).some(animation=>animation.effect.getTiming().duration===duration),
      'a successful save starts the configured row fade');
   }else if(action==='works') open(anchor);
   await save.finish(reason,refused);
  };
  const failure=(row,reason)=>{
   // A lost Remove restores the row. Collapse it to check the table notice.
   if(action==='remove' && recordIsOpen(row)) row.querySelector('.list-toggle').click();
   const label=action==='works' ? row.dataset.key : 'Item '+row.dataset.number;
   reasons.set(row.dataset.key,label+': '+reason);
   check(shown(),'the table shows '+[...reasons.values()].join(' '));
  };
  for(const row of [first,second,third]){
   await save(row);
   check(shown(),'a successful save leaves no notice');
  }
  const refused=action==='works';
  await save(older,'Fixture first failure',refused);failure(older,'Fixture first failure');
  await save(newer,'Fixture latest failure');failure(newer,'Fixture latest failure');
  await save(next);
  check(shown(),'a later success adds no notice');
  for(const newerReason of ['Fixture newer overlapping failure','']){
   const olderSave=await startSave(older),newerSave=await startSave(newer);
   if(action==='works') open(anchor);
   await newerSave.finish(newerReason);
   if(newerReason) failure(newer,newerReason);
   await olderSave.finish('Fixture older overlapping failure');
   if(action==='remove') failure(older,'Fixture older overlapping failure');
   else check(shown(),'an older failure changes no Review notice');
   if(newerReason){
    check(newerSave.form.querySelector('[data-send-status]').textContent.includes(newerReason),
     'the newer failure stays on its row');
   }
   check(olderSave.form.querySelector('[data-send-status]').textContent.includes('Fixture older overlapping failure'),
    'the older failure stays on its row');
  }
  if(action==='remove'){
   for(const expire of expirations) expire();
   sessionStorage.setItem('refused-item',reload.dataset.number);
  }
  await save(reload,'Fixture failure before reload');
  failure(reload,'Fixture failure before reload');
  sessionStorage.setItem(reloadKey,JSON.stringify(failures));
  location.reload();
  return;
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>'''.replace('ACTION', json.dumps(action)).encode()
    return firefox_probe_results(page.replace(b'<head>', b'<head>'+setup, 1).replace(b'</body>', probe+b'</body>'))


class FilterControlTests(unittest.TestCase):
    def test_chip_row_starts_with_all_and_renders_counts(self) -> None:
        row = record_table.chip_row('Owner', (
            record_table.Chip('one', '<span>One</span>', 0),
            record_table.Chip('all', 'All', 2),
            record_table.Chip('two', 'Two'),
        ), 'one')
        self.assertIn('role="group" aria-label="Owner" data-filter-row="owner"', row)
        self.assertEqual([part.split('"', 1)[0] for part in row.split('data-filter-value="')[1:]],
                         ['all', 'one', 'two'])
        self.assertIn('aria-pressed="false" data-filter-count="2">All <b>2</b>', row)
        self.assertIn('aria-pressed="true" data-filter-count="0"><span>One</span> <b>0</b>', row)
        self.assertIn('data-filter-count="">Two <b></b>', row)
        self.assertEqual(row,
                         '<div class="record-filter-row" role="group" aria-label="Owner" data-filter-row="owner">'
                         + '<span aria-hidden="true">Owner</span><div id="list-owner">'
                         + '<button type="button" id="filter-owner-all" data-filter-value="all"'
                         + ' aria-pressed="false" data-filter-count="2">All <b>2</b></button>'
                         + '<button type="button" id="filter-owner-one" data-filter-value="one"'
                         + ' aria-pressed="true" data-filter-count="0"><span>One</span> <b>0</b></button>'
                         + '<button type="button" id="filter-owner-two" data-filter-value="two"'
                         + ' aria-pressed="false" data-filter-count="">Two <b></b></button></div></div>')
        self.assertIn('aria-label="Filter by &quot;words&quot;"',
                      record_table.words_box('review-search', 'Filter by "words"'))

    def test_control_keeps_zero_chips_and_selects_all_if_selection_is_hidden(self) -> None:
        node = shutil.which('node') or str(next(Path('/nix/store').glob('*nodejs*/bin/node')))
        result = subprocess.run([node, '-e', record_table.SCRIPT + r'''
const assert=require('node:assert/strict'),row=new EventTarget(),changes=[];
const buttons=['all','one','two'].map(value=>{
 const button=new EventTarget(),attributes={},count={};
 Object.assign(button,{dataset:{filterValue:value},hidden:false,
  setAttribute:(name,text)=>attributes[name]=text,getAttribute:name=>attributes[name],
  querySelector:()=>count,closest:()=>button});
 return button;
});
Object.assign(row,{querySelectorAll:()=>buttons,hasAttribute:()=>false});
filterControl.bind(row,value=>changes.push(value));
filterControl.setCounts(row,{all:2,one:2});
assert.equal(buttons[2].dataset.filterCount,'0');
assert.equal(buttons[2].querySelector('b').textContent,'0');
assert.equal(buttons[2].hidden,false);
const click=new Event('click');
Object.defineProperty(click,'target',{value:buttons[2]});
row.dispatchEvent(click);
assert.deepEqual(changes,['two']);
assert.equal(buttons[2].getAttribute('aria-pressed'),'true');
assert.equal(filterControl.setVisible(row,['one']),'all');
assert.equal(buttons[0].hidden,false);
assert.equal(buttons[0].getAttribute('aria-pressed'),'true');
assert.equal(buttons[2].hidden,true);
assert.equal(filterControl.select(row,'two'),'all');
assert.deepEqual(changes,['two']);
'''], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)


class LinkedTableTests(unittest.TestCase):
    def render(self, fragment: str, *, query: str = '', closed_item: str = '',
               park_open_card: bool = False) -> dict[str, object]:
        node = shutil.which('node') or str(next(Path('/nix/store').glob('*nodejs*/bin/node')))
        _, start, rest = review_page.SCRIPT.partition('let failedDelivery=null;')
        table_script = start + rest.partition('\nasync function afterRowAnimations(')[0]
        source = ('const fragment=' + json.dumps(fragment) + ';\n'
                  + 'const queryString=' + json.dumps(query) + ';\n'
                  + 'const closedItem=' + json.dumps(closed_item) + ';\n'
                  + 'const parkOpenCard=' + json.dumps(park_open_card) + ';\n') + r'''
const element=()=>({hidden:false,textContent:'',dataset:{},value:'',
 hasAttribute(key){return Object.hasOwn(this,key);},
 setAttribute(key,value){this[key]=value;},getAttribute(key){return this[key] ?? null;},
 toggleAttribute(key,present){if(present)this[key]='';else delete this[key];return present;},
 classList:{toggle(){}},
 addEventListener(type,listener){this[type]=listener;}});
let notice=null;
const empty=element();empty.after=value=>{notice=value;};
const search=element();
const makeChips=values=>values.map(filterValue=>{
 const count=element();
 return {...element(),dataset:{filterValue},
  getAttribute(name){return this[name] ?? null;},
  querySelector:selector=>selector==='b' ? count : null};
});
const owners=makeChips(['all','staff:one','staff:two']);
const chips=makeChips(['all','change','question','investigations']);
const shows=makeChips(['open','Waiting','Done','all']);
const owner={...element(),matches:()=>false,querySelectorAll:()=>owners};
const show={...element(),matches:()=>false,querySelectorAll:()=>shows};
const type={...element(),querySelectorAll:()=>chips,querySelector:()=>chips[3]};
const rows=[
 {key:'sdlc/C1830',state:'Open',type:'change',owner:'one',parked:'false'},
 {key:'hana/Q10',state:'Open',type:'question',owner:'two',parked:'true'},
 {key:'other/C9',state:'Done',type:'change',owner:'two',parked:'false'},
].map((data,index)=>{
 const detail=element(),toggle=element(),row=element();
 const dataset={...data,id:data.key,unreadAnswer:false,hiddenUntil:data.parked==='true' ? Date.now()+60000 : 0,
  order:String(index),sortValues:'[]',title:'fixture',number:data.key.toLowerCase()};
 return {...element(),dataset,
  querySelector:selector=>selector==='[data-detail]' ? detail : selector==='.list-toggle' ? toggle : row};
});
const index=new Map(rows.map(({dataset})=>[dataset.key,dataset]));
const table={append(){},addEventListener(){},getAttribute:()=> 'Review'};
const content={
 dataset:{},addEventListener(){},
 querySelector:selector=>({'[data-filter-row="owner"]':owner,'[data-filter-row="show"]':show,
  '[data-filter-row="type"]':type,'#list-search':search,
  '[data-empty]':empty,'table':table,'[data-missing-keys]':notice})[selector],
 querySelectorAll:selector=>selector==='[data-list-item]' ? rows : [],
};
class MutationObserver{observe(){} disconnect(){}}
const document={createElement:element,getElementById:()=>null};
const location={search:queryString,hash:fragment,pathname:'/console/review.html'};
const history={replaceState(_state,_title,url){this.url=url;}};
const window={},parent=window,pendingSaves=new Map(),saved=new Map();
const loadBodies=()=>{},rememberItem=()=>{},reviewDraftWords=()=>'';
''' + record_table.SCRIPT + console.REVIEW_PLACE_SCRIPT + review_page.RECORD_LINK_SCRIPT + r'''
const createTable=createRecordTable;
{
const createRecordTable=options=>createTable({...options,entries:undefined,mount:undefined});
''' + review_page.REVIEW_CARD_BODY_SCRIPT + review_page.REVIEW_QUEUE_SCRIPT + table_script + r'''
view.place();view.apply(false);
if(parkOpenCard){
 view.opened.add('sdlc/C1830');view.apply(false);
 index.get('sdlc/C1830').hiddenUntil=Date.now()+60000;
 view.apply(false);
}
if(closedItem){
 view.bind();
 view.opened.delete(closedItem);view.apply(false);
 search.value='fixture';search.input({target:search});
}
console.log(JSON.stringify({
 itemInUrl:new URLSearchParams(history.url?.split('#')[1]).get('item'),
 shown:rows.filter(row=>!row.hidden).map(row=>row.dataset.key),
 expanded:rows.filter(recordIsOpen).map(row=>row.dataset.key),
 missing:notice && !notice.hidden ? notice.textContent : '',
 selectedType:chips.find(chip=>chip.getAttribute('aria-pressed')==='true')?.dataset.filterValue,
 counts:Object.fromEntries(shows.map(chip=>[chip.dataset.filterValue,chip.querySelector('b').textContent])),
 chips:Object.fromEntries(chips.map(chip=>[chip.dataset.filterValue,chip.querySelector('b').textContent])),
 owners:Object.fromEntries(owners.map(chip=>{
  const value=filterControl.ownerId(chip);
  return [value,(value || 'All')+' ('+chip.querySelector('b').textContent+')'];
 })),
}));
}
'''
        result = subprocess.run([node, '-e', source], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return cast(dict[str, object], json.loads(result.stdout))

    def test_an_open_card_leaves_the_view_when_parked_elsewhere(self) -> None:
        result = self.render('#show=all', park_open_card=True)
        self.assertEqual(result['expanded'], ['sdlc/C1830'])
        self.assertEqual(result['shown'], ['other/C9'])

    def test_explicit_item_remains_visible_outside_the_linked_keys(self) -> None:
        result = self.render('#show=all&key=sdlc%2FC1830&item=hana%2FQ10')
        self.assertEqual(result['shown'], ['sdlc/C1830', 'hana/Q10'])
        self.assertEqual(result['expanded'], ['hana/Q10'])

    def test_review_query_aliases_win_and_fragment_supplies_the_type(self) -> None:
        result = self.render('#state=Waiting&owner=two&item=hana%2FQ10&q=absent&type=change',
                             query='?show=all&showrunner=one&row=sdlc%2FC1830&q=fixture')
        self.assertEqual(result['shown'], ['sdlc/C1830'])
        self.assertEqual(result['expanded'], ['sdlc/C1830'])
        self.assertEqual(result['selectedType'], 'change')

    def test_search_does_not_write_a_closed_review_row_to_the_address(self) -> None:
        result = self.render('#show=all&item=hana%2FQ10', closed_item='hana/Q10')
        self.assertEqual(result['expanded'], [])
        self.assertIsNone(result['itemInUrl'])

    def test_missing_linked_keys_have_a_plain_notice_and_keep_found_cards(self) -> None:
        for keys, shown in (('key=missing%2FC7&key=missing%2FQ8', []),
                            ('key=sdlc%2FC1830&key=missing%2FC7&key=missing%2FQ8', ['sdlc/C1830'])):
            with self.subTest(keys=keys):
                result = self.render('#show=all&' + keys)
                self.assertEqual(result['shown'], shown)
                self.assertEqual(result['missing'], 'missing/C7 is no longer on the Review page.\n'
                                 + 'missing/Q8 is no longer on the Review page.')

    def test_linked_counts_include_selected_parked_cards_and_exclude_other_rows(self) -> None:
        result = self.render('#show=all&key=hana%2FQ10')
        self.assertEqual(result['shown'], ['hana/Q10'])
        self.assertEqual(result['counts'], {'open': '1', 'Waiting': '0', 'Done': '0', 'all': '1'})
        self.assertEqual(result['chips'], {'all': '1', 'change': '0', 'question': '1', 'investigations': '0'})
        self.assertEqual(result['owners'], {'': 'All (1)', 'one': 'one (0)', 'two': 'two (1)'})


if __name__ == '__main__':
    _ = unittest.main()
