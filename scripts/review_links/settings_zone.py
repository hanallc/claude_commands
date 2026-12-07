"""Choose the operational time zone from Settings."""
from __future__ import annotations

import html
from datetime import datetime, timezone
from functools import cache
from zoneinfo import ZoneInfo, available_timezones

from scripts.lib import user_zone
from scripts.review_links import page_frame, record_table

CITY_REGIONS = frozenset(("Africa", "America", "Antarctica", "Arctic", "Asia", "Atlantic",
                          "Australia", "Europe", "Indian", "Pacific"))


def city(name: str) -> str:
    return name.rsplit("/", 1)[-1].replace("_", " ")


@cache
def cities() -> tuple[str, ...]:
    """List the IANA city zones in city order."""
    return tuple(sorted((name for name in available_timezones() if name.partition("/")[0] in CITY_REGIONS),
                        key=lambda name: (city(name).casefold(), name)))


def _clock(name: str, instant: datetime) -> str:
    return instant.astimezone(ZoneInfo(name)).strftime("%H:%M %Z")


def form(path: str, token: str) -> str:
    """Render the current zone and a searchable list of city zones."""
    current = user_zone.user_zone_name()
    zone_name = html.escape(current, quote=True)
    instant = datetime.now(timezone.utc)
    rows = "".join(
        f'<button type="button" id="zone-city-{index}" role="option" tabindex="-1" aria-selected="false"'
        + f' data-zone="{html.escape(name, quote=True)}" data-city="{html.escape(city(name), quote=True)}">'
        + f'<span>{html.escape(city(name))} <small>· {html.escape(name.rsplit("/", 1)[0].replace("_", " "))}</small></span>'
        + f'<time>{html.escape(_clock(name, instant))}</time></button>'
        for index, name in enumerate(cities()))
    picker = (f'<button type="button" id="time-zone-picker" data-zone="{zone_name}" title="{zone_name}"'
              + ' aria-expanded="false" aria-controls="time-zone-menu">'
              + f'<span>{html.escape(city(current))}</span> <time>{html.escape(_clock(current, instant))}</time>'
              + '<span aria-hidden="true">⌄</span></button>'
              + '<div id="time-zone-menu" hidden>'
              + '<input id="time-zone-search" type="text" placeholder="Find a city" aria-label="Find a city"'
              + ' role="combobox" aria-expanded="true" aria-controls="time-zone-cities"'
              + ' aria-autocomplete="list" autocomplete="off">'
              + '<div id="time-zone-cities" role="listbox" aria-label="Cities">' + rows + '</div>'
              + '<p id="time-zone-empty" role="status" hidden>No cities match.</p></div>')
    control = record_table.labelled_chip_row(
        "Time zone", picker, filter_key="time-zone",
        label_html='<strong>Time zone</strong><span id="time-zone-help">'
                   + 'Sets the time zone for pages, reports, and messages.</span>')
    return (f'<form method="post" action="{path}" class="card" id="time-zone">'
            + f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
            + control + page_frame.action_failure("time-zone-error") + '</form>')


STYLE = '''
[data-filter-row=time-zone]>div{position:relative}
#time-zone-picker{gap:10px;white-space:nowrap;background:var(--card)}
#time-zone time,#time-zone small{color:var(--ink-2);white-space:nowrap}
#time-zone-menu{position:absolute;right:0;top:calc(100% + 5px);z-index:3;
width:min(24rem,calc(100vw - 72px));padding:6px;border:1px solid var(--line);
border-radius:9px;background:var(--card);box-shadow:0 8px 24px var(--edge)}
#time-zone-search{width:100%;margin-bottom:6px;padding:7px 10px}
#time-zone-cities{max-height:min(19rem,45vh);overflow:auto}
#time-zone-cities button{display:flex;align-items:center;justify-content:space-between;gap:10px;
width:100%;padding:6px 10px;text-align:left;border:0;border-radius:5px;background:transparent}
#time-zone-cities button[hidden]{display:none}
#time-zone-cities button:hover{background:var(--hover)}
#time-zone-cities button[aria-selected=true]{background:var(--filter-selected-bg);color:var(--filter-selected-ink)}
#time-zone-cities button[aria-selected=true] :is(time,small){color:inherit}
#time-zone-empty{margin:4px 10px;color:var(--ink-2)}
@media(max-width:650px){#time-zone-menu{left:0;right:auto}}
'''


SCRIPT = r'''
(() => {
 const form=document.getElementById('time-zone'), error=document.getElementById('time-zone-error');
 const picker=document.getElementById('time-zone-picker'), menu=document.getElementById('time-zone-menu');
 const search=document.getElementById('time-zone-search'), list=document.getElementById('time-zone-cities');
 const empty=document.getElementById('time-zone-empty');
 const letters=text=>text.normalize('NFKD').toLowerCase().replace(/[\p{M}\s]/gu,'');
 const options=Array.from(list.children,button=>({button,city:letters(button.dataset.city)}));
 const formatters=new Map();
 let visible=[], active, toast, saving=false;
 function clock(button,now){
  const name=button.dataset.zone;
  if(!formatters.has(name)){
   try{
    formatters.set(name,new Intl.DateTimeFormat('en-US',{timeZone:name,hour:'2-digit',minute:'2-digit',
     hourCycle:'h23',timeZoneName:'short'}));
   }catch{formatters.set(name,null);}
  }
  const text=formatters.get(name)?.format(now);
  if(text) button.querySelector('time').textContent=text;
 }
 function clocks(){
  const now=new Date();
  clock(picker,now);
  if(!menu.hidden) visible.forEach(button=>clock(button,now));
 }
 function activate(button,scroll=false){
  active?.setAttribute('aria-selected','false');
  active=button;
  if(active){
   active.setAttribute('aria-selected','true');
   search.setAttribute('aria-activedescendant',active.id);
   if(scroll) active.scrollIntoView({block:'nearest'});
  }else search.removeAttribute('aria-activedescendant');
 }
 function filter(){
  const wanted=letters(search.value);
  visible=[];
  for(const option of options){
   let next=0;
   for(const letter of option.city) if(letter===wanted[next]) next++;
   option.button.hidden=next<wanted.length;
   if(!option.button.hidden) visible.push(option.button);
  }
  empty.hidden=visible.length>0;
  list.scrollTop=0;
  activate(visible[0]);
  clocks();
 }
 function close(restoreFocus=false){
  menu.hidden=true;
  picker.setAttribute('aria-expanded','false');
  if(restoreFocus) picker.focus();
 }
 function select(name){
  picker.dataset.zone=picker.title=name;
  picker.firstElementChild.textContent=name.split('/').at(-1).replaceAll('_',' ');
  clocks();
 }
 async function choose(button){
  if(!button || saving) return;
  close(true);
  saving=true;
  showActionFailure(error);
  const body=new URLSearchParams({zone:button.dataset.zone,token:form.elements.token.value});
  try{
   const started=performance.now();
   const response=await fetch(form.action,{method:'POST',body});
   const result=await response.json();
   if(!response.ok) throw new Error(result.reason || 'The time zone could not be saved.');
   toast?.close();
   select(result.zone);
   const transit=Math.max(0,(performance.now()-started)/1000-result.processing_seconds);
   const remaining=result.remaining_seconds-transit;
   const saved=toast=heldFetch.showSaved({hold:remaining>0 ? result.hold : '',
    seconds:remaining>0 ? remaining : 3,reason:result.reason,undoLabel:'Undo time zone change'});
   saved.done.then(undone=>{
    if(undone && toast===saved) select(result.previous);
   }).catch(failure=>{
    if(toast===saved) showActionFailure(error,failure.message);
   });
  }catch(failure){showActionFailure(error,failure.message || 'The time zone could not be saved.');}
  finally{saving=false;}
 }
 form.addEventListener('submit',event=>event.preventDefault());
 picker.addEventListener('click',()=>{
  if(saving) return;
  if(!menu.hidden){close(true);return;}
  menu.hidden=false;
  picker.setAttribute('aria-expanded','true');
  search.value='';
  filter();
  search.focus();
 });
 search.addEventListener('input',filter);
 search.addEventListener('keydown',event=>{
  if(event.key==='Enter'){event.preventDefault();choose(active);}
  else if(event.key==='Escape'){event.preventDefault();close(true);}
  else if(event.key==='ArrowDown' || event.key==='ArrowUp'){
   event.preventDefault();
   const next=visible.indexOf(active)+(event.key==='ArrowDown' ? 1 : -1);
   activate(visible[Math.max(0,Math.min(visible.length-1,next))],true);
  }
 });
 list.addEventListener('click',event=>choose(event.target.closest('button[data-zone]')));
 document.addEventListener('focusin',event=>{if(!form.contains(event.target)) close();});
 document.addEventListener('pointerdown',event=>{if(!form.contains(event.target)) close();});
 setInterval(clocks,15000);
})();
'''
