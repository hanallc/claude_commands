"""Choose the operational time zone from Settings."""
from __future__ import annotations

import html
from datetime import datetime, timezone
from functools import cache
from importlib.resources import files
from pathlib import Path
from zoneinfo import TZPATH, ZoneInfo, ZoneInfoNotFoundError, available_timezones

from scripts.lib import user_zone
from scripts.review_links import page_frame, record_table

CITY_REGIONS = frozenset(("Africa", "America", "Antarctica", "Arctic", "Asia", "Atlantic",
                          "Australia", "Europe", "Indian", "Pacific"))
OLD_CITY_NAMES = {
    "America/Buenos_Aires": "America/Argentina/Buenos_Aires",
    "America/Louisville": "America/Kentucky/Louisville",
    "Asia/Calcutta": "Asia/Kolkata",
    "Europe/Kiev": "Europe/Kyiv",
}


def city(name: str) -> str:
    return name.rsplit("/", 1)[-1].replace("_", " ")


@cache
def cities() -> tuple[str, ...]:
    """List the geographic zones and UTC in city order."""
    available = available_timezones()
    table = _zone_table()
    if table:
        listed = {fields[2] for line in table.splitlines() if not line.startswith("#")
                  if len(fields := line.split("\t")) >= 3}
        names = available & listed
    else:
        names = {name for name in available if OLD_CITY_NAMES.get(name) not in available}
    names = {name for name in names if name.partition("/")[0] in CITY_REGIONS}
    return tuple(sorted(names | {"UTC"}, key=lambda name: (city(name).casefold(), name)))


def _zone_table() -> str:
    """Read the IANA table that keeps one entry for each geographic zone."""
    for folder in TZPATH:
        try:
            return (Path(folder) / "zone.tab").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
    try:
        return files("tzdata.zoneinfo").joinpath("zone.tab").read_text(encoding="utf-8")
    except (ImportError, OSError, UnicodeError):
        return ""


def _label(local: datetime) -> str:
    short_name = local.strftime("%Z")
    if any(letter.isalpha() for letter in short_name):
        return short_name
    offset = local.strftime("%z")
    return "UTC" if offset == "+0000" else f"UTC{offset[:3]}:{offset[3:]}"


def clock_label(name: str, instant: datetime) -> str:
    """Get the clock label for a saved or previous zone."""
    try:
        return _label(instant.astimezone(ZoneInfo(name)))
    except (ZoneInfoNotFoundError, ValueError):
        return ""


def _clock(name: str, instant: datetime) -> str:
    local = instant.astimezone(ZoneInfo(name))
    return f'<time><span>{local:%H:%M}</span> <span>{html.escape(_label(local))}</span></time>'


def form(path: str, token: str) -> str:
    """Render the current zone and a searchable list of city zones."""
    current = user_zone.user_zone_name()
    zone_name = html.escape(current, quote=True)
    instant = datetime.now(timezone.utc)
    rows = "".join(
        f'<button type="button" id="zone-city-{index}" role="option" tabindex="-1" aria-selected="false"'
        + f' data-zone="{html.escape(name, quote=True)}" data-city="{html.escape(city(name), quote=True)}">'
        + f'<span>{html.escape(city(name))} <small>· {html.escape(name.rsplit("/", 1)[0].replace("_", " "))}</small></span>'
        + _clock(name, instant) + '</button>'
        for index, name in enumerate(cities()))
    picker = (f'<button type="button" id="time-zone-picker" data-zone="{zone_name}" title="{zone_name}"'
              + ' aria-expanded="false" aria-controls="time-zone-menu">'
              + f'<span>{html.escape(city(current))}</span> ' + _clock(current, instant)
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
    return (f'<form method="post" action="{path}" class="settings-row" id="time-zone">'
            + f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
            + control + page_frame.action_failure("time-zone-error") + '</form>')


STYLE = '''
[data-filter-row=time-zone]>div{position:relative}
#time-zone-picker{gap:10px;min-height:26px;padding:0 10px;white-space:nowrap;background:var(--card)}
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
@media(max-width:470px){#time-zone-menu{left:0;right:auto}}
'''


SCRIPT = r'''
(() => {
 const form=document.getElementById('time-zone'), error=document.getElementById('time-zone-error');
 const picker=document.getElementById('time-zone-picker'), menu=document.getElementById('time-zone-menu');
 const search=document.getElementById('time-zone-search'), list=document.getElementById('time-zone-cities');
 const empty=document.getElementById('time-zone-empty');
 const fold=text=>text.normalize('NFKD').toLowerCase().replace(/\p{M}/gu,'');
 const withoutSpaces=text=>text.replace(/\s/gu,'');
 const options=Array.from(list.children,button=>{
  const city=fold(button.dataset.city);
  const words=city.split(/[^\p{L}\p{N}]+/u).filter(Boolean);
  const initials=words.map(word=>word[0]).join('');
  return {button,city,words,initials,joined:withoutSpaces(city)};
 });
 const formatters=new Map();
 let visible=[], active, toast, choice=0;
 let confirmed=[picker.dataset.zone,picker.querySelector('time span:last-child').textContent];
 function clock(button,now){
  const name=button.dataset.zone;
  if(!formatters.has(name)){
   try{
    formatters.set(name,new Intl.DateTimeFormat('en-US',{timeZone:name,hour:'2-digit',minute:'2-digit',
     hourCycle:'h23'}));
   }catch{formatters.set(name,null);}
  }
  const time=formatters.get(name)?.format(now);
  if(time) button.querySelector('time span').textContent=time;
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
 function shortestSpan(city,wanted){
  if(!wanted) return 0;
  let shortest=Infinity;
  for(let start=city.indexOf(wanted[0]);start!==-1;start=city.indexOf(wanted[0],start+1)){
   let end=start;
   for(let next=1;next<wanted.length;next++){
    end=city.indexOf(wanted[next],end+1);
    if(end===-1) return shortest;
   }
   shortest=Math.min(shortest,end-start+1);
   if(shortest===wanted.length) break;
  }
  return shortest;
 }
 function filter(){
  const wanted=withoutSpaces(fold(search.value));
  const matches=[];
  for(const option of options){
   const span=shortestSpan(option.city,wanted);
   option.button.hidden=span===Infinity;
   if(option.button.hidden) continue;
   let rank=2;
   if(option.joined.startsWith(wanted)) rank=0;
   else if(option.words.some(word=>word.startsWith(wanted)) || option.initials.startsWith(wanted)) rank=1;
   matches.push({button:option.button,rank,span});
  }
  // Keep the original city order when the rank and span match.
  matches.sort((a,b)=>a.rank-b.rank || a.span-b.span);
  visible=matches.map(match=>match.button);
  list.append(...visible);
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
 function select(name,label){
  picker.dataset.zone=picker.title=name;
  picker.firstElementChild.textContent=name.split('/').at(-1).replaceAll('_',' ');
  picker.querySelector('time span:last-child').textContent=label;
  clocks();
 }
 async function choose(button){
  if(!button) return;
  close(true);
  showActionFailure(error);
  const id=++choice;
  toast?.close();
  toast=undefined;
  select(button.dataset.zone,button.querySelector('time span:last-child').textContent);
  const body=new URLSearchParams({zone:button.dataset.zone,token:form.elements.token.value});
  try{
   const response=await heldFetch.setting(form.action,{method:'POST',body,
    slot:'setting/zone',replace:true,itemName:'Time zone',buttonName:button.dataset.zone});
   const result=await pageSaveReply(response);
   noteSaveSuccess('Settings');
   if(result.replaced) return;
   const city=confirmed=[result.zone ?? button.dataset.zone,
    result.label ?? button.querySelector('time span:last-child').textContent];
   if(choice!==id) return;
   select(...confirmed);
   const remaining=result.remaining_seconds;
   const saved=toast=heldFetch.showSaved({hold:remaining>0 ? result.hold : '',
    seconds:remaining>0 ? remaining : 3,reason:result.reason,undoLabel:'Undo time zone change',
    onUndo(){
     toast=undefined;
     select(result.previous,result.previous_label);
     return ()=>{if(choice===id) select(...confirmed);};
    }});
   saved.done.then(undone=>{
    if(!undone || confirmed!==city) return;
    confirmed=[result.previous,result.previous_label];
    if(choice===id){
     select(...confirmed);
     toast=heldFetch.showSaved({hold:'',seconds:3,reason:'Restored. The Mac gets it when it is on.'});
    }
   }).catch(failure=>{
    if(choice===id) showActionFailure(error,failure.message);
   });
  }catch(failure){
   if(choice!==id) return;
   select(...confirmed);
   showSaveFailure(error,'Settings',failure);
  }
 }
 form.addEventListener('submit',event=>event.preventDefault());
 picker.addEventListener('click',()=>{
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
