"""Share the Scheduled controls between New item and the List editor."""
from scripts.production import repeat_rule
from scripts.review_links import record_table


REPEAT_CHOICES = (
    ("none", "Does not repeat"), ("daily", "Daily"), ("weekly", "Weekly"),
    ("monthly", "Monthly"), ("yearly", "Annually"),
    ("weekdays", "Every weekday (Monday to Friday)"), ("custom", "Custom…"),
)


def repeat_fields(identity: str = "") -> str:
    """Render the Repeat menu. The List gives an identity for its visible label and custom button."""
    label = f'<label data-repeat-field for="{identity}" hidden>Repeat</label>' if identity else ''
    name = f'id="{identity}"' if identity else 'aria-label="Repeat"'
    custom = '<button type="button" data-edit-custom hidden>Edit custom repeat</button>' if identity else ''
    return (label + f'<select {name} data-repeat hidden>'
            + ''.join(f'<option value="{value}">{text}</option>' for value, text in REPEAT_CHOICES)
            + '</select>' + custom + '<p role="status" data-schedule-status></p>')


FIELDS = ('<fieldset class="schedule-fields" aria-label="Schedule" data-schedule data-end-date-label="On" hidden><div data-schedule-picker><input type="hidden" data-start>'
          + record_table.DATE_TIME_FIELDS + '</div>' + repeat_fields() + '</fieldset>')


CUSTOM = """
<template data-shared id="schedule-custom-repeat">
<dialog class="schedule-dialog" aria-label="Custom recurrence" data-custom-repeat>
<h3>Custom recurrence</h3>
<div class="schedule-line">
<label>Repeat every <input data-repeat-interval type="number" min="1" max="2147483647" value="1"></label>
<select data-repeat-frequency aria-label="Repeat unit">
<option value="DAILY">day</option><option value="WEEKLY">week</option>
<option value="MONTHLY">month</option><option value="YEARLY">year</option>
</select>
</div>
<div data-repeat-week class="schedule-line" role="group" aria-label="Repeat on" hidden>
<span>Repeat on</span>
""" + ''.join(
    f'<button type="button" data-weekday="{day}" aria-label="{day.name.title()}" aria-pressed="false">'
    + day.name[0] + '</button>'
    for day in (repeat_rule.Weekday.SUNDAY, *tuple(repeat_rule.Weekday)[:6])
) + """
</div>
<label data-repeat-month hidden>Repeat on
<select data-repeat-month-day><option value="date"></option><option value="weekday"></option></select></label>
<fieldset><legend>Ends</legend>
<label><input type="radio" name="repeat-end" value="never" checked> Never</label>
<div class="schedule-line">
<label><input type="radio" name="repeat-end" value="date"> <span data-end-date-name>On a date</span></label>
<input type="date" aria-label="End date" data-repeat-end-date>
</div>
<div class="schedule-line">
<label><input type="radio" name="repeat-end" value="count"> After</label>
<label><input type="number" min="1" max="2147483647" value="13" data-repeat-count aria-label="Occurrences"> <span data-occurrences>occurrences</span></label>
</div>
</fieldset>
<p role="status" data-repeat-start-status></p>
<p role="status" data-dialog-status></p>
<div class="schedule-buttons"><button type="button" data-change-start hidden>Change start date</button>
<button type="button" data-cancel>Cancel</button>
<button type="button" class="primary" data-done>Done</button></div>
</dialog></template>
"""


STYLE = '''
:is(.schedule-fields,.schedule-dialog) :is(select,input:not([type=radio])){
 font:inherit;padding:5px 7px;min-width:0;max-width:100%;border:1px solid var(--line);
 border-radius:8px;background:var(--bg);color:var(--ink)
}
.schedule-dialog{width:min(26rem,calc(100vw - 32px));max-height:calc(100dvh - 32px);
 box-sizing:border-box;overflow:auto;padding:16px;border:1px solid var(--line);
 border-radius:12px;color:var(--ink);background:var(--card);box-shadow:0 10px 32px #0006}
[data-schedule] .schedule-dialog{width:min(330px,calc(100vw - 32px))}
.schedule-dialog::backdrop{background:#0005}
@media(min-width:1100px){
 .schedule-dialog[data-beside-picker]{margin:0;inset:auto;left:var(--schedule-left);top:var(--schedule-top)}
}
.schedule-dialog [hidden]{display:none!important}
.schedule-dialog h3{margin:0 0 12px;font-size:1rem}
.schedule-dialog fieldset{display:grid;gap:8px;margin:12px 0;padding:0;border:0}
.schedule-dialog [data-scope-this]:has(input:disabled){opacity:.6}
.schedule-dialog legend{padding:0 0 6px;color:var(--ink-2)}
.schedule-line,.schedule-buttons{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.schedule-buttons{justify-content:flex-end;margin-top:12px}
.schedule-dialog button{font:inherit;border:1px solid var(--line);border-radius:8px;min-height:34px;
 padding:4px 10px;background:var(--bg);color:var(--ink);cursor:pointer}
.schedule-dialog :is(.primary,[aria-pressed=true]){background:var(--accent);color:#fff}
.schedule-dialog [type=number]{width:4rem}
.schedule-dialog[data-custom-repeat] [data-weekday]{border-radius:50%;box-sizing:border-box;width:32px;height:32px;
 min-width:32px;min-height:32px;padding:0;border:0}
.schedule-dialog [data-repeat-interval]{width:3rem;text-align:center}
.schedule-dialog [data-repeat-week]{column-gap:7px}
.schedule-dialog [data-repeat-count]:disabled+span{opacity:.45}
.schedule-dialog [data-repeat-week] span{width:100%}
.schedule-dialog [data-repeat-week]{margin-top:12px}
.schedule-dialog [data-repeat-month]:not([hidden]){display:grid;gap:6px;margin-top:12px}
.schedule-dialog input:disabled{opacity:.45}
.schedule-dialog fieldset .schedule-line>label:first-child{min-width:84px}
.schedule-dialog input[type=radio]{accent-color:var(--accent)}
[data-schedule]:not([hidden]){display:grid;justify-items:start;gap:10px;border:0;margin:0;padding:0;min-width:0}
[data-schedule-picker] .schedule-date-row{display:flex;align-items:center;gap:8px;max-width:100%}
[data-schedule-picker] .later-time{margin:0;position:static}
[data-schedule-picker] .later-time label>span,[data-schedule-picker] [hidden]{display:none!important}
[data-schedule-picker] [data-schedule-zone]{color:var(--ink-2);font-size:13px}
[data-schedule-picker] .schedule-date-row :is([data-schedule-date],[data-later-time]),.schedule-fields [data-repeat]{
 box-sizing:border-box;height:36px;min-height:36px;padding:6px 10px;font:inherit;background:var(--bg);
 border:1px solid var(--line);border-radius:8px;color:var(--ink);white-space:nowrap}
[data-schedule-picker] .schedule-date-row [data-later-time]{width:64px;text-align:center}
.schedule-fields [data-repeat]{width:fit-content;max-width:100%;cursor:pointer}
@supports (appearance:base-select){
 .schedule-fields [data-repeat],.schedule-fields [data-repeat]::picker(select){appearance:base-select}
 .schedule-fields [data-repeat]::picker(select){background:var(--card);color:var(--ink);border:1px solid var(--line);
  border-radius:10px;padding:4px;box-shadow:0 6px 18px #0004}
 .schedule-fields [data-repeat] option{padding:6px 10px;border-radius:6px}
 .schedule-fields [data-repeat] option::checkmark{display:none}
 .schedule-fields [data-repeat] option:checked{background:color-mix(in srgb,var(--accent) 28%,var(--card));color:var(--ink)}
}
[data-schedule-picker] [popover]{position:fixed;inset:auto;margin:0;overflow:auto;box-sizing:border-box;
 width:min(280px,95vw);padding:12px;border:1px solid var(--line);border-radius:12px;
 background:var(--card);color:var(--ink);box-shadow:0 8px 24px #0005}
[data-schedule-picker] [data-later-times]{width:130px;padding:4px}
[data-schedule-picker] [role=option]{padding:7px 12px;cursor:pointer;border-radius:6px}
[data-schedule-picker] [role=option]:hover,[data-schedule-picker] [role=option][aria-selected=true]{background:color-mix(in srgb,var(--accent) 28%,var(--card));color:var(--ink)}
[data-schedule-picker] .later-month-header,[data-schedule-picker] .later-month-header>div{
 display:flex;justify-content:space-between;align-items:center}
[data-schedule-picker] [data-calendar] button{font:inherit;margin:0;border:1px solid transparent;border-radius:50%;
 width:32px;height:32px;min-height:32px;padding:0;background:none;color:var(--ink);cursor:pointer}
[data-schedule-picker] .later-month-header button{font-size:22px}
[data-schedule-picker] [data-later-grid]{margin:6px 0 0}
[data-schedule-picker] [data-later-grid]>div{display:grid;grid-template-columns:repeat(7,1fr);justify-items:center;gap:2px}
[data-schedule-picker] [role=columnheader]{font-size:12px;padding:6px 0;color:var(--ink-2)}
[data-schedule-picker] [data-calendar] [aria-current=date]{border-color:var(--accent)}
[data-schedule-picker] [data-calendar] button:disabled{opacity:.35;cursor:default}
[data-schedule-picker] [data-calendar] [aria-selected=true]{background:var(--accent);color:white}
[data-schedule-status]{margin:0;color:var(--error)}

:is([data-schedule-status],[data-dialog-status],[data-repeat-start-status]):empty{display:none}
'''


SCRIPT = r'''
const scheduleControls=(()=>{
const weekdays=['SU','MO','TU','WE','TH','FR','SA'];
const ordinalNames=['','first','second','third','fourth'];
const weekdayName=new Intl.DateTimeFormat('en-US',{timeZone:'UTC',weekday:'long'});
const monthDayName=new Intl.DateTimeFormat('en-US',{timeZone:'UTC',month:'long',day:'numeric'});
function scheduleDate(wall){
 const date=parseDateTimeDraft(wall)?.date;
 if(!date) return null;
 const day=date.getUTCDate(),weekday=weekdays[date.getUTCDay()];
 const last=new Date(date);last.setUTCDate(day+7);
 const ordinal=last.getUTCMonth()!==date.getUTCMonth() ? -1 : Math.ceil(day/7);
 return {date,day,weekday,ordinal,monthly:(ordinal===-1 ? 'last' : ordinalNames[ordinal])+' '+weekdayName.format(date)};
}
function repeatChoices(start){
 return {
  none:['Does not repeat',''],
  daily:['Daily','FREQ=DAILY'],
  weekly:['Weekly on '+weekdayName.format(start.date),'FREQ=WEEKLY;BYDAY='+start.weekday],
  monthly:['Monthly on the '+start.monthly,'FREQ=MONTHLY;BYDAY='+start.ordinal+start.weekday],
  yearly:['Annually on '+monthDayName.format(start.date),'FREQ=YEARLY'],
  weekdays:['Every weekday (Monday to Friday)','FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR'],
 };
}
function repeatParts(rule){
 return Object.fromEntries(rule.split(';').filter(Boolean).map(part=>part.split('=')));
}
function repeatEndEpoch(until){
 return Date.parse(until.replace(/(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z/,'$1-$2-$3T$4:$5:$6Z'));
}
function dateInZone(zone,epoch){
 const {year,month,day}=zoneParts(zone,epoch);
 return [year,month,day].map((value,index)=>String(value).padStart(index===0 ? 4 : 2,'0')).join('-');
}
function scheduleDialog(template,parent){
 const dialog=document.getElementById(template).content.firstElementChild.cloneNode(true);
 parent.append(dialog);
 dialog.addEventListener('close',()=>dialog.remove(),{once:true});
 dialog.addEventListener('keydown',event=>{
  event.stopPropagation();
  if(event.key==='Enter' && event.target.matches('input')){
   event.preventDefault();dialog.querySelector('[data-done]').click();
  }
 });
 dialog.querySelector('[data-cancel]').onclick=()=>dialog.close();
 return dialog;
}
function customRepeat(parent,start,rule,zone){
 const dialog=scheduleDialog('schedule-custom-repeat',parent);
 const field=name=>dialog.querySelector('[data-repeat-'+name+']');
 const parts=repeatParts(rule),frequency=field('frequency'),interval=field('interval');
 if(parent.dataset.endDateLabel) dialog.querySelector('[data-end-date-name]').textContent=parent.dataset.endDateLabel;
 const days=[...field('week').querySelectorAll('button')],monthDay=field('month-day');
 const endDate=field('end-date'),count=field('count');
 const endRadio=value=>dialog.querySelector('[name=repeat-end][value="'+value+'"]');
 frequency.value=parts.FREQ ?? 'WEEKLY';interval.value=parts.INTERVAL ?? '1';
 const weeklyDays=parts.FREQ==='WEEKLY' && parts.BYDAY ? parts.BYDAY.split(',') : [start.weekday];
 for(const button of days) button.setAttribute('aria-pressed',String(weeklyDays.includes(button.dataset.weekday)));
 monthDay.options[0].textContent='Monthly on day '+start.day;
 monthDay.options[1].textContent='Monthly on the '+start.monthly;
 monthDay.value=parts.FREQ==='MONTHLY' && parts.BYDAY ? 'weekday' : 'date';
 const startDate=start.date.toISOString().slice(0,10);
 const defaultEnd=new Date(start.date);
 defaultEnd.setUTCDate(start.day+13*7);
 endDate.value=defaultEnd.toISOString().slice(0,10);
 if(parts.UNTIL){
  endDate.value=dateInZone(zone,repeatEndEpoch(parts.UNTIL));
  endRadio('date').checked=true;
 }else if(parts.COUNT){
  count.value=parts.COUNT;endRadio('count').checked=true;
 }
 const end=()=>dialog.querySelector('[name=repeat-end]:checked').value;
 const done=dialog.querySelector('[data-done]'),changeStart=dialog.querySelector('[data-change-start]');
 const startStatus=dialog.querySelector('[data-repeat-start-status]');
 const selectedDays=()=>days.filter(button=>button.getAttribute('aria-pressed')==='true').map(button=>button.dataset.weekday);
 const showFields=()=>{
  for(const option of frequency.options){
   option.textContent=option.textContent.replace(/s$/,'')+(interval.valueAsNumber===1 ? '' : 's');
  }
  dialog.querySelector('[data-occurrences]').textContent=count.valueAsNumber===1 ? 'occurrence' : 'occurrences';
  field('week').hidden=frequency.value!=='WEEKLY';
  field('month').hidden=frequency.value!=='MONTHLY';
  endDate.disabled=end()!=='date';count.disabled=end()!=='count';
  const selected=selectedDays(),weekly=frequency.value==='WEEKLY';
  done.disabled=weekly && !selected.includes(start.weekday);
  changeStart.hidden=!done.disabled || !selected.length;
  startStatus.textContent=!weekly ? '' : !selected.length ? 'Select at least one repeat day.'
   : done.disabled ? 'The start date must fall on a selected repeat day.' : '';
 };
 for(const button of days) button.onclick=()=>{
  button.setAttribute('aria-pressed',String(button.getAttribute('aria-pressed')==='false'));
  showFields();
 };
 dialog.addEventListener('change',showFields);
 dialog.addEventListener('input',event=>{event.stopPropagation();showFields();});
 showFields();
 return new Promise(resolve=>{
  let result=null;
  dialog.addEventListener('close',()=>resolve(result),{once:true});
  const save=changeDate=>{
   const status=dialog.querySelector('[data-dialog-status]');
   const rule=['FREQ='+frequency.value];
   if(!interval.value || !interval.validity.valid || end()==='count' && (!count.value || !count.validity.valid)){
    status.textContent='Enter a positive whole number.';return;
   }
   if(interval.valueAsNumber!==1) rule.push('INTERVAL='+interval.valueAsNumber);
   if(frequency.value==='WEEKLY'){
    const order=[...weekdays.slice(1),weekdays[0]];
    const selected=selectedDays();
    rule.push('BYDAY='+order.filter(day=>selected.includes(day)).join(','));
   }
   if(frequency.value==='MONTHLY') rule.push(monthDay.value==='date' ? 'BYMONTHDAY='+start.day : 'BYDAY='+start.ordinal+start.weekday);
   if(end()==='count') rule.push('COUNT='+count.valueAsNumber);
   if(end()==='date'){
    if(!endDate.value || endDate.value<startDate){status.textContent='Choose an end date on or after the start.';return;}
    const date=new Date(endDate.value+'T00:00:00Z');
    const local=zoneEpoch(zone,date.getUTCFullYear(),date.getUTCMonth()+1,date.getUTCDate(),24*60)-1000;
    rule.push('UNTIL='+new Date(local).toISOString().replace(/[-:]|\.\d{3}/g,''));
   }
   result={rule:rule.join(';'),changeDate};
   dialog.close();
  };
  done.onclick=()=>save(false);
  changeStart.onclick=()=>save(true);
  dialog.showModal();
  const picker=parent.getBoundingClientRect(),box=dialog.getBoundingClientRect();
  if(innerWidth-picker.right>=box.width+32){
   dialog.dataset.besidePicker='';
   dialog.style.setProperty('--schedule-left',(picker.right+16)+'px');
   dialog.style.setProperty('--schedule-top',Math.max(16,Math.min(picker.top,innerHeight-box.height-16))+'px');
  }
 });
}

function describeRepeat(rule,zone){
 const parts=repeatParts(rule),interval=Number(parts.INTERVAL || 1);
 const unit={DAILY:'day',WEEKLY:'week',MONTHLY:'month',YEARLY:'year'}[parts.FREQ];
 const name=day=>weekdayName.format(new Date(Date.UTC(2023,0,1+weekdays.indexOf(day))));
 let text=interval===1 ? 'Every '+unit : 'Every '+interval+' '+unit+'s';
 if(parts.FREQ==='WEEKLY' && parts.BYDAY)
  text+=' on '+new Intl.ListFormat('en-US').format(parts.BYDAY.split(',').map(name));
 if(parts.BYMONTHDAY) text+=' on day '+parts.BYMONTHDAY;
 if(parts.FREQ==='MONTHLY' && parts.BYDAY){
  const ordinal=Number(parts.BYDAY.slice(0,-2));
  text+=' on the '+(ordinal===-1 ? 'last' : ordinalNames[ordinal])+' '+name(parts.BYDAY.slice(-2));
 }
 if(parts.COUNT) text+=' for '+parts.COUNT+(parts.COUNT==='1' ? ' occurrence' : ' occurrences');
 if(parts.UNTIL) text+=' until '+new Intl.DateTimeFormat('en-US',{timeZone:zone,dateStyle:'medium'}).format(repeatEndEpoch(parts.UNTIL));
 return text;
}
function bindRepeat(panel,until,zone,edit,openCalendar,startChanged=()=>true){
 const {start='',rule='',repeatStart,repeatText,repeatZone,repeatOffset}=panel.dataset;
 const select=panel.querySelector('[data-repeat]'),status=panel.querySelector('[data-schedule-status]');
 const words=panel.querySelector('[data-schedule-words]');
 const label=panel.querySelector('[data-repeat-field]'),custom=panel.querySelector('[data-edit-custom]');
 const initialDay=scheduleDate(start)?.date.getTime();
 const savedChoices=repeatStart ? repeatChoices(scheduleDate(repeatStart)) : {};
 const savedPreset=Object.keys(savedChoices).find(key=>savedChoices[key][1]===rule);
 let choice,customRule,repeatEdited;
 function restore(draft){
  choice=draft?.choice ?? (savedPreset || (rule==='FREQ=WEEKLY' ? 'weekly' : rule ? 'custom' : 'none'));
  customRule=draft?.rule ?? rule;
  repeatEdited=Boolean(draft);
  update();
 }
 const preset=(at,value)=>repeatChoices(at)[value]?.[1];
 const datePreset=()=>['weekly','monthly','yearly'].includes(choice);
 const savedOption=new Option(repeatText || '','saved');
 savedOption.disabled=true;
 function repeatChange(at){
  if(!at) return undefined;
  const candidate=choice==='custom' ? customRule : preset(at,choice);
  const dateRuleChanged=datePreset() && repeatChoices(at)[choice][0]!==repeatText;
  if(repeatEdited){
   if(candidate!==rule || (rule && repeatZone!==zone()) || dateRuleChanged) return candidate;
  }else if(dateRuleChanged && startChanged() && at.date.getTime()!==initialDay){
   return candidate;
  }
 }
 function repeatStartError(repeat,changedStart){
  if(until.hasAttribute('data-missing-time')) return 'This time does not exist on this date.';
  if(!changedStart && repeat===undefined) return '';
  const nextRule=repeatParts(repeat ?? rule);
  if(!nextRule.BYDAY && !nextRule.BYMONTHDAY && !nextRule.UNTIL) return '';
  const epoch=dateTimeDraftEpoch(zone(),changedStart ? until.value : start);
  if(!Number.isFinite(epoch)) return '';
  if(nextRule.UNTIL && epoch>repeatEndEpoch(nextRule.UNTIL))
   return 'Choose an end date on or after the start.';
  const day=repeat!==undefined ? dateInZone(zone(),epoch)
   : repeatZone ? dateInZone(repeatZone,epoch)
   : new Date(epoch+Number(repeatOffset)*1000).toISOString().slice(0,10);
  const at=scheduleDate(day+'T00:00');
  if(nextRule.FREQ==='WEEKLY' && nextRule.BYDAY && !nextRule.BYDAY.split(',').includes(at.weekday))
   return 'The start date must fall on a selected repeat day.';
  if(nextRule.FREQ==='MONTHLY'){
   const ordinal=nextRule.BYDAY?.startsWith('-') ? at.ordinal : Math.ceil(at.day/7);
   if((nextRule.BYMONTHDAY && Number(nextRule.BYMONTHDAY)!==at.day) ||
      (nextRule.BYDAY && nextRule.BYDAY!==ordinal+at.weekday))
    return 'The start date must match the monthly repeat day.';
  }
  return '';
 }
 function update(){
  const at=scheduleDate(until.value);
  select.hidden=Boolean(words && !words.value.trim()) || !at;
  if(label) label.hidden=select.hidden;
  if(custom) custom.hidden=select.hidden || choice!=='custom';
  const repeat=repeatChange(at);
  status.textContent=select.hidden ? '' : repeatStartError(repeat,startChanged());
  if(!at) return;
  const choices=repeatChoices(at);
  for(const [value,[label]] of Object.entries(choices)) select.querySelector('[value='+value+']').textContent=label;
  savedOption.textContent=choice!=='custom' ? repeatText
   : customRule===rule ? 'Custom · '+repeatText : describeRepeat(customRule,zone());
  const showSaved=choice==='custom' || datePreset() && repeat===undefined && choices[choice][0]!==repeatText;
  if(showSaved) select.prepend(savedOption);
  else savedOption.remove();
  select.value=showSaved ? 'saved' : choice;
  select.querySelector('[value=weekdays]').disabled=['SU','SA'].includes(at.weekday) && choice!=='weekdays';
 }
 const openCustom=async()=>{
  const at=scheduleDate(until.value);
  if(!at) return;
  const saved=await customRepeat(panel,at,choice==='custom' ? customRule : preset(at,choice),zone());
  if(saved){choice='custom';customRule=saved.rule;repeatEdited=true;}
  update();
  if(saved) edit();
  if(saved?.changeDate) openCalendar();
  else select.focus({preventScroll:true});
 };
 custom?.addEventListener('click',openCustom);
 select.addEventListener('input',event=>event.stopPropagation());
 select.addEventListener('change',()=>{
  status.textContent='';
  if(select.value==='custom') void openCustom();
  else{choice=select.value;repeatEdited=true;update();edit();}
 });

 return {restore,update,edited:()=>repeatEdited,draft:()=>({choice,rule:customRule}),
  change:()=>repeatChange(scheduleDate(until.value)),error:repeatStartError};
}

function bindNew(panel,settings,edit){
 const start=panel.querySelector('[data-start]'),status=panel.querySelector('[data-schedule-status]');
 let zone=settings.zone;
 const picker=bindDateTimeFields(panel.querySelector('[data-schedule-picker]'),start,{zone:()=>zone,settings:()=>settings});
 const repeat=bindRepeat(panel,start,()=>zone,edit,picker.openCalendar);
 picker.setCompact(true);
 function restore(draft){
  zone=draft?.zone || settings.zone;
  start.value=draft?.start || '';
  picker.reset(draft?.unfinished);
  repeat.restore(draft?.repeatState ?? (draft?.repeat ? {choice:'custom',rule:draft.repeat} : undefined));
 }
 function setZone(name){
  if(zone===name) return;
  zone=name;picker.refresh();repeat.update();
 }
 start.addEventListener('input',event=>{if(event.detail?.edited) edit();});
 function valid(){
  repeat.update();
  if(!start.hasAttribute('data-missing-time') && !(dateTimeDraftEpoch(zone,start.value)>Date.now())) status.textContent='Select a time in the future.';
  return !status.textContent;
 }
 const payload=()=>({start:start.value,zone,repeat:repeat.change() ?? ''});
 // An editable draft has no zone: it follows the present user zone.
 return {restore,setZone,valid,payload,draft:()=>({...payload(),zone:undefined,
  unfinished:picker.unfinished(),repeatState:repeat.draft()})};
}
return {dialog:scheduleDialog,bindRepeat,bindNew};
})();
'''
ASSETS = f'<style data-shared>{STYLE}</style>{CUSTOM}<script data-shared>{SCRIPT}</script>'
