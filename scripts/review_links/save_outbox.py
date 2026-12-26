"""Keep a browser save until the server confirms the result."""

import json

from scripts.review_links import save_fault, send_hold

UNREADABLE_SAVE = "The server response is unreadable."
UNCONFIRMED_SAVE = "The server did not confirm the save."
# A full browser store has space for the words of a refused save, but not for a long reason.
LONG_REFUSAL = "The server refused the save. The browser had no space for the reason."
# The List page puts the words of a refused Tell or Ask back in their box. An Accounts save has no words.
KEPT_WORDS = " Your words are still in the box."

IMAGE_PREFIX = "Image: "
IMAGE_LINES = "const PREFIX = " + repr(IMAGE_PREFIX) + r""";
const NAME = /\/([0-9a-f]{20}\.(?:png|jpeg|gif|webp))$/;
const pictureOnly = PREFIX.trimEnd();
function imageLine(line) {
 return line.startsWith(PREFIX) && NAME.test(line.slice(PREFIX.length).trim());
}
"""

# The List frame can use an older outbox from the console window.
TYPED_WORDS = IMAGE_LINES + r"""
function hasTypedWords(value){
 return (value ?? '').split('\n').some(line=>line.trim() && line.trim()!==pictureOnly && !imageLine(line));
}
"""

SCRIPT = r'''window.saveOutbox || (() => {
''' + TYPED_WORDS + r''' const prefix='console-save:',refusedPrefix='console-refused:',base=HOLD_PATH+'/',requestHeader=REQUEST_HEADER,olderHeader=OLDER_HEADER,faultHeader=FAULT_HEADER;
 const delays=[1000,2000,5000,10000,15000],olderTries=3;
 const wakeups=new Set();
 let consoleView=window;
 try{if(window.top.saveOutbox) consoleView=window.top;}catch{}
 if(consoleView!==window){
  window.saveOutbox=consoleView.saveOutbox;
  addEventListener('pageshow',saveOutbox.resume);
  return;
 }
 const active=new Map(),running=new WeakMap(),slots=new Map(),undoInThisWindow=new WeakSet();
 const replies=new Map(),senders=new WeakMap(),retried=new WeakSet();
 // Frames in this window share the same reader. Other windows can show the same refusal.
 const refusalGraceMs=5000,readers=new Map(),shown=new Set();
 function sender(entry){return senders.get(entry) || window;}
 const frameSignals=new WeakMap();
 const unavailable=Symbol('storage unavailable');
 // The browser could not read or write these entries during their last update.
 const unwritten=new WeakSet();
 let order=0;
 const staged=new Map(),files=new Map(),returns=new WeakMap(),writes=new WeakMap();
 let draftDatabase;
 function openDraftStore(){
  draftDatabase ||= new Promise((resolve,reject)=>{
   const request=indexedDB.open('console.new-item',1);
   request.onupgradeneeded=()=>request.result.createObjectStore('submitted');
   request.onsuccess=()=>resolve(request.result);
   request.onerror=()=>reject(request.error);
  });
  return draftDatabase;
 }
 function draftTransaction(mode,action){
  return openDraftStore().then(database=>new Promise((resolve,reject)=>{
   const transaction=database.transaction('submitted',mode);
   const request=action(transaction.objectStore('submitted'));
   transaction.oncomplete=()=>resolve(request.result);
   transaction.onabort=()=>reject(transaction.error);
   if(mode==='readwrite') transaction.commit();
  }));
 }
 function describe(pictures,limit){
  return pictures.map((file,index)=>({
   id:crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint8Array(12))).join('-'),
   name:Array.from(file.name || 'Picture '+(index+1)).slice(0,200).join(''),number:index+1,
   type:file.type,tooLarge:file.size>limit
  }));
 }
 function stage(id,rows,pictures,restore,view=window){
  if(!rows?.length) return;
  // A closed frame never finishes its copy of the page. An empty file then names the missing picture.
  const closed=view===window ? null : new Promise(done=>view.addEventListener('pagehide',()=>done(new Blob()),{once:true}));
  if(closed) pictures=pictures.map(file=>file?.then ? Promise.race([file,closed]) : file);
  staged.set(id,{rows,pictures,restore});
 }
 function forgetPicture(row){
  files.delete(row.id);
  void draftTransaction('readwrite',store=>store.delete(row.id)).catch(()=>{});
 }
 function discardPictures(rows){
  for(const row of rows ?? []) forgetPicture(row);
  const key=rows?.find(row=>row.editKey)?.editKey;
  if(key) void draftTransaction('readwrite',store=>store.delete(key)).catch(()=>{});
 }
 async function pictureFile(row){
  const file=files.get(row.id) ?? (await draftTransaction('readonly',store=>store.get(row.id)))?.file;
  if(file || !row.editKey) return file;
  return (await draftTransaction('readonly',store=>store.get(row.editKey)))?.[row.number-1];
 }
 async function keepPicture(row,file){
  if(!file) return;
  files.set(row.id,file);
  const ready=await file;
  if(!files.has(row.id)) return;
  await draftTransaction('readwrite',store=>store.put({file:ready},row.id));
 }
 // The server gives the time with its confirmation. After it, the picture stays here and gets no new try.
 function triesEnded(entry){return Date.now()-entry.pressedAt>entry.keepSeconds*1000;}
 // The server makes the image from the saved copy of the page. A failed image gets one more try.
 async function captureImage(entry,{path,page,key},file){
  // A Response of this window can read a file that a closed frame made.
  const page_capture=await new Response(file).json();
  const request=(query,options)=>window.fetch(path+(query ? '?'+new URLSearchParams(query) : ''),
   {cache:'no-store',...options,signal:AbortSignal.timeout(entry.timeout)});
  for(let attempt=0,failures=0;!triesEnded(entry);attempt++){
   try{
    const {token}=await (await request({page},{headers:{'X-New-Item-Route':'producer'}})).json();
    const started=token && await request(null,{method:'POST',headers:{'Content-Type':'application/json'},
     body:JSON.stringify({token,page_capture,capture_key:key})});
    if(started && started.status>=400 && started.status<500 && started.status!==403) return new Blob();
    while(started?.ok && !triesEnded(entry)){
     const image=await request({capture_key:key},{headers:{'X-Review-Token':token}});
     if(image.status===200) return await image.blob();
     if(image.status===404 && ++failures>1) return new Blob();
     if(image.status!==202) break;
     await retryAfter(250);
    }
   }catch{} // Try again after a lost connection or a slow answer.
   await retryAfter(delays[Math.min(attempt,delays.length-1)]);
  }
 }
 async function sendPicture(entry,row){
  // A reload during the upload needs the file. The words never wait for this write.
  await writes.get(row);
  const hold=entry.hold || entry.id;
  const url='/console/save-picture?'+new URLSearchParams({hold,number:row.number,name:row.name});
  const headers={'Content-Type':row.type || 'application/octet-stream'};
  let body=new Uint8Array();
  if(row.tooLarge) headers['X-Picture-Too-Large']='1';
  else{
   let file;
   for(let attempt=0;;attempt++){
    if(triesEnded(entry)) return;
    let absent=false;
    try{file=await pictureFile(row);absent=!file;}catch{}
    // A page that closed before it stored the file cannot store it later.
    if(file || absent && Date.now()-entry.pressedAt>10*entry.timeout) break;
    if(entry.stored && read(entry.key)===null){active.delete(entry.key);return;}
    await retryAfter(delays[Math.min(attempt,delays.length-1)]);
   }
   if(row.capture && !file?.size) headers['X-No-Page-Copy']='1';
   else try{
    // The tries can end before the server makes the image.
    if(row.capture && !(file=await captureImage(entry,row.capture,file))) return;
    body=await file.arrayBuffer();
   }catch{} // Zero bytes name a picture that nobody can read.
  }
  if(!await exchange(entry,url,{method:'POST',headers,body},'picture')) return;
  entry.pictures=entry.pictures.filter(other=>other.id!==row.id);
  if(entry.pictures.length) update(entry);
  else remove(entry);
  if(row.editKey && !entry.pictures.some(other=>other.editKey===row.editKey)) discardPictures([row]);
  else forgetPicture(row);
 }
 function sendPictures(entry){
  entry.confirmed=true;
  update(entry);
  // The words arrived, so the press does not wait now.
  changed();
  setTimeout(()=>{for(const row of entry.pictures) void sendPicture(entry,row);},0);
 }
 function changed(){window.dispatchEvent(new Event('console-save-changed'));}
 // Read each press of this browser that has no final reply.
 function waiting(){
  let keys;
  try{keys=Object.keys(localStorage);}catch{return [];}
  return keys.filter(key=>key.startsWith(prefix))
   .map(key=>unwritten.has(active.get(key)) ? active.get(key) : read(key))
   .filter(entry=>entry?.stored && !entry.final && entry.pressedAt);
 }
 function unanswered(){
  // Only the open page keeps a press that the browser cannot store.
  // The words of a confirmed press arrived. Only its pictures can still wait.
  return [...active.values()].filter(entry=>!entry.stored && !entry.final && entry.pressedAt)
   .concat(waiting()).filter(entry=>!entry.confirmed);
 }
 function lastPress(){
  return unanswered().sort((a,b)=>b.pressedAt-a.pressedAt || b.order-a.order)[0];
 }
 // Only the open page that made the press can take its pictures back.
 function returnPictures(entry){
  const restore=returns.get(entry);
  returns.delete(entry);
  restore?.();
  return Boolean(restore);
 }
 function write(entry,value=entry){
  try{localStorage.setItem(entry.key,JSON.stringify(value));unwritten.delete(entry);return true;}
  catch{unwritten.add(entry);return false;}
 }
 function read(key){
  try{return JSON.parse(localStorage.getItem(key));}catch{return unavailable;}
 }
 function sharedState(entry){
  const saved=entry.stored ? read(entry.key) : null;
  if(!saved || saved===unavailable) return saved;
  if(saved.refusalRead) entry.refusalRead=true;
  if(!unwritten.has(entry)) entry.reached=saved.reached;
  return saved;
 }
 // The server gives a hold ID with 'held', proves the save with 'applied' and removes both facts with 'missing'.
 function update(entry,fact,saved=sharedState(entry)){
  if(fact==='missing'){
   delete entry.hold;
   delete entry.reached;
  }else if(fact==='applied') entry.reached=true;
  if(saved===unavailable) unwritten.add(entry);
  const useStored=saved && !unwritten.has(entry) && (!fact || fact==='mark');
  if(entry.reached){
   delete entry.unsavedReason;
   delete entry.fault;
  }else if(useStored && !fact){
   entry.unsavedReason=saved.unsavedReason;
   entry.fault=saved.fault;
  }
  if(!saved || saved===unavailable || saved.final && !(entry.final && (entry.confirmed || entry.refused))) return;
  // Keep the hold of a running result read for its next request. Only a server reply changes the shared hold.
  write(entry,useStored ? {...entry,hold:saved.hold} : entry);
 }
 function remove(entry){
  if(!entry.key) return;
  discardPictures(entry.pictures);
  active.delete(entry.key);
  senders.delete(entry);
  if(!entry.stored || read(entry.key)===unavailable) return;
  try{localStorage.removeItem(entry.key);changed();}catch{}
 }
 function faultOf(reply){return reply?.headers.get(faultHeader);}
 // Each window reads this reason: 'save_failed' from the server, 'server_error', 'no_answer' or none.
 // The server names the cause of a failed save in the fault header. An older server gives no name.
 function mark(entry,state,named){
  const saved=sharedState(entry);
  const applied=state==='applied';
  const unsavedReason=applied || entry.reached ? undefined : state;
  const fault=!unsavedReason ? undefined : unsavedReason==='no_answer' ? navigator.onLine===false ? 'no_network' : 'no_answer' :
   named || 'other';
  const same=save=>(!applied || save.reached) && save.unsavedReason===unsavedReason && save.fault===fault;
  // A different window can write its own reason, so compare also with the stored entry.
  if(same(entry) && (!saved || saved===unavailable || same(saved))) return;
  entry.unsavedReason=unsavedReason;
  entry.fault=fault;
  update(entry,applied ? 'applied' : 'mark',saved);
  changed();
 }
 function failed(entry,code){
  entry.failedAt??=Date.now();
  if(code==='console_down') entry.code=code;
  update(entry);
  const detail={id:entry.id,failedAt:entry.failedAt,code:entry.code};
  consoleView.dispatchEvent(new CustomEvent('console-save-failed',{detail}));
 }
 function retryAfter(ms){
  return new Promise(resolve=>{
   const wake=()=>{clearTimeout(timer);wakeups.delete(wake);resolve();};
   const timer=setTimeout(wake,ms);
   wakeups.add(wake);
  });
 }
 // Give each attempt a new deadline. A signal from the caller applies only to the first attempt.
 async function exchange(entry,url,options,stage,initialSignal){
  const left=frameSignals.get(entry);
  // The browser completes a keepalive request after its frame closes, but its answer never arrives here.
  const closedFrame=options.keepalive && left && new Promise((_,reject)=>left.addEventListener('abort',()=>reject(left.reason),{once:true}));
  if(closedFrame) closedFrame.catch(()=>{});
  let drops=0,olderFailures=0;
  for(let attempt=0;;attempt++){
   if(stage==='picture' && triesEnded(entry)) return;
   const older=stage==='post' ? olderSaves(entry) : [];
   if(older.length){
    // A server that runs can still give no answer to one save. That is a failure of this save.
    // In an outage the newer save cannot arrive either, so do not count the try.
    const {accepted,fault,lost}=await sendOlder(older).catch(async error=>{
     const late=error.name==='TimeoutError';
     return {accepted:await serverRuns(entry.timeout) ? false : null,fault:late ? 'older_save' : undefined,lost:!late};
    });
    if(accepted===false) olderFailures++;
    if(accepted===null || !accepted && olderFailures<=olderTries){
     // A reload also drops these requests one time, as below.
     if(accepted===false || drops++) mark(entry,accepted===null || lost ? 'no_answer' : 'server_error',fault);
     failed(entry);
     await retryAfter(delays[Math.min(attempt,delays.length-1)]);
     continue;
    }
   }
   let code,signal,errorReply,closed=false,firstDrop=false;
   const frame=frameSignals.get(entry);
   const keepalive=!attempt && Boolean(options.keepalive);
   const answered=answer=>keepalive && closedFrame ? Promise.race([answer,closedFrame]) : answer;
   try{
    const timeout=AbortSignal.timeout(entry.timeout);
    const ends=[!attempt && initialSignal,!keepalive && !frame?.aborted && frame].filter(Boolean);
    signal=ends.length ? AbortSignal.any([...ends,timeout]) : timeout;
    const response=await answered(sender(entry).fetch(url,{...options,signal,keepalive}));
    const state=response.headers.get('X-Send-Hold');
    const outcome=response.headers.get('X-Send-Hold-Outcome');
    if(stage==='confirm'){
     if(response.status===404 && ['missing','undone','confirmed'].includes(outcome) ||
        response.ok && response.status!==202 && state!=='pending'){
      if(entry.pictures?.length) entry.keepSeconds=JSON.parse(await response.clone().text()).keep_seconds;
      return response;
     }
     if(state==='pending'){
      await retryAfter(delays[Math.min(attempt,delays.length-1)]);
      continue;
     }
    }else{
     // Fetch can resolve before the last byte arrives.
     const body=await answered(response.clone().text());
     const json=stage==='picture' || state==='held' || state==='pending' || response.headers.get('Content-Type')?.includes('application/json');
     const refusal=entry.keepRefusal && response.status>=400 && response.status<500 &&
      (stage==='post' || stage==='result' && outcome==='result');
     let reply=null;
     if((json || refusal) && response.status!==204){
      try{reply=JSON.parse(body);}catch(error){if(!refusal) throw error;}
     }
     code=reply?.code;
     errorReply=reply ? response : undefined;
     if(stage==='post' && response.status===403 && code==='stale_token' &&
        ['/console/review/new-item','/console/studio/new-item'].includes(entry.path)){
      const draft=JSON.parse(entry.body);
      const query=draft.page ? '?'+new URLSearchParams({page:draft.page}) : '';
      const fresh=await sender(entry).fetch(entry.path+query,{cache:'no-store',signal:AbortSignal.timeout(entry.timeout),
       headers:{'X-New-Item-Route':'producer'}});
      if(fresh.ok){
       const {token,recipients}=await fresh.json();
       if(!token || draft.token===token) return response;
       if(draft.recipient_id && !recipients?.some(row=>row.id===draft.recipient_id &&
          (draft.kind!=='proposal' || row.proposal))) return response;
       draft.token=token;
       options.body=entry.body=JSON.stringify(draft);
       update(entry);
       continue;
      }
      if(fresh.status<500) return response;
      throw new Error();
     }
     if(refusal && (typeof reply?.reason!=='string' || !reply.reason.trim())){
      const headers=new Headers(response.headers);
      headers.set('Content-Type','application/json');
      return Response.json({...(typeof reply==='object' ? reply : {}),reason:UNREADABLE_SAVE},{status:response.status,headers});
     }
     if(stage==='picture'){
      if(response.status===200 && ['stored','unreadable'].includes(reply?.result)) return response;
     }else if(response.status<500){
      if(stage==='result' && state==='pending' && response.status===202){
       // The server has the press. Only its delivery waits, so no later fault makes the press unsaved.
       mark(entry,reply.save_applied ? 'applied' : reply.save_failed ? 'save_failed' : undefined,faultOf(response));
       return response;
      }
      if(stage==='post' && state==='held'){mark(entry);return response;}
      if(response.status!==202 && (stage!=='result' ||
         ['result','confirmed','missing','undone'].includes(outcome))) return response;
      if(response.status===202){
       mark(entry);
       await retryAfter(delays[Math.min(attempt,delays.length-1)]);
       continue;
      }
     }
    }
   }catch{
    errorReply=undefined;
    firstDrop=signal?.reason?.name!=='TimeoutError' && !drops++;
    // A page that closes stops its request. This is not a failed send, so it gives no outage time.
    closed=signal?.aborted && signal.reason?.name==='AbortError' || keepalive && Boolean(frame?.aborted);
   }
   if(stage!=='picture' && !closed){
    // A reload also drops its request one time. Only a second drop shows an outage.
    // Only this server sends an error with a JSON body.
    if(stage!=='confirm' && !firstDrop) mark(entry,errorReply ? 'server_error' : 'no_answer',faultOf(errorReply));
    failed(entry,code);
   }
   await retryAfter(delays[Math.min(attempt,delays.length-1)]);
  }
 }
 function find(id){
  const key=prefix+id;
  if(active.has(key)) return active.get(key);
  const entry=read(key);
  return entry===unavailable ? undefined : entry;
 }
 function start(id,url,headers,body,item,button,seconds,slot,replace,pasted,keepRefusal,hasWords,group){
  const key=prefix+id;
  const existing=active.get(key) ?? read(key);
  if(existing && existing!==unavailable && !existing.refused){staged.delete(id);return existing;}
  const path=new URL(url,location.href);
  const batch=staged.get(id) ?? pasted;
  staged.delete(id);
  if(batch){
   headers.set('X-Save-Pictures',String(batch.rows.length));
   const capture=batch.rows.at(-1)?.capture;
   if(capture) headers.set('X-Save-Page-Copy',capture.key);
  }
  const older=unanswered().filter(entry=>entry.id!==id).map(entry=>entry.id);
  if(older.length) headers.set(olderHeader,older.join(' '));
  const entry={id,key,slot,order:++order,
   path:path.pathname+path.search,headers:[...headers],body,item,button,hasWords,pressedAt:Date.now(),
   stored:true,timeout:(seconds ?? 30)*1000,...(keepRefusal && {keepRefusal:true,itemKey:keepRefusal.item}),group};
  active.set(entry.key,entry);

  if(batch){
   entry.pictures=batch.rows;
   // New item gives no restore function, because its open dialog keeps the files.
   returns.set(entry,batch.restore ?? (()=>{}));
   for(const row of batch.rows) writes.set(row,keepPicture(row,batch.pictures[row.number-1]).catch(()=>{}));
  }
  entry.stored=existing!==unavailable && write(entry);
  changed();
  if(slot && replace){
   for(const older of active.values()){
    if(older!==entry && older.slot===slot && !older.sent && (!older.stored || entry.stored && read(older.key)!==unavailable)){
     older.replaced=true;
     remove(older);
    }
   }
  }
  return entry;
 }
 async function post(entry,options={}){
  entry.sent=true;
  update(entry);
  const response=await exchange(entry,entry.path,{...options,method:'POST',headers:entry.headers,body:entry.body},'post',options.signal);
  if(response.headers.get('X-Send-Hold')==='held'){
   entry.hold=(await response.clone().json()).hold;
   linkHold(entry);
   update(entry,'held');
   // The server has the press now, so each window can say that it is saved.
   changed();
  }
  return response;
 }
 async function confirm(entry,returned){
  await exchange(entry,base+(entry.hold || entry.id)+'/confirm',{method:'POST',
   headers:{[requestHeader]:entry.id,'X-Save-Pressed-Ms':String(entry.pressedAt),
            'X-Save-Delay-Ms':String(entry.delay)}},'confirm');
  settlePictures(entry,returned);
 }
 function settlePictures(entry,returned){
  if(returned || !entry.pictures?.length) remove(entry);
  else if(entry.accepted) sendPictures(entry);
  else{
   // No page can take these pictures back, and no item can get them. The browser keeps them.
   entry.refused=true;
   update(entry);
  }
 }
 function remember(key,reply){
  replies.set(key,reply);
  if(replies.size>64) replies.delete(replies.keys().next().value);
 }
 addEventListener('storage',event=>{
  if(!event.key || event.key.startsWith(prefix)) changed();
  if(!event.key?.startsWith(prefix) || !event.newValue) return;
  try{
   const entry=JSON.parse(event.newValue);
   if(entry.final) remember(event.key,entry.final);
   else if(entry.leftAt && !document.hidden && window===window.top && !active.has(event.key)) void send(entry);
  }catch{}
 });
 function finalReply(entry){return entry.final || read(entry.key)?.final || replies.get(entry.key);}
 // A window that closes writes to its entries. A visible window then continues their retries with the same request IDs.
 addEventListener('pagehide',()=>{
  for(const entry of active.values()){
   const saved=entry.stored && !entry.final ? read(entry.key) : null;
   if(saved && saved!==unavailable && !saved.final) write({...saved,leftAt:Date.now()});
  }
 });
 function saved(entry){
  const reply=finalReply(entry);
  // Without a reply, nothing proves that the server has the words. The page keeps them.
  return reply ? new Response(reply.body,reply) : Response.json({reason:UNCONFIRMED_SAVE},{status:503});
 }
 function handlesRefusal(id){return readers.has(id) || shown.has(id);}
 // The hold can have both stored replies and requests that still wait for the same reply.
 function joinedIds(hold,clear=false){
  const ids=new Set([hold]);
  try{
   for(const key of Object.keys(localStorage)){
    if(!key.startsWith(prefix) && !key.startsWith(refusedPrefix)) continue;
    const record=read(key);
    if(record?.hold!==hold) continue;
    if(key.startsWith(refusedPrefix)) ids.add(key.slice(refusedPrefix.length));
    else{
     ids.add(record.id);
     if(clear && !record.final){
      record.refusalRead=true;
      const live=active.get(key);
      if(live) live.refusalRead=true;
      write(record);
     }
    }
   }
  }catch{}
  return ids;
 }
 async function replyFields(response){
  return {status:response.status,headers:[...response.headers],
   body:response.body===null ? null : await response.clone().text()};
 }
 function linkHold({id,hold}){
  if(!hold) return;
  const reader=readers.get(hold) ?? readers.get(id);
  if(reader){
   readers.set(id,reader);
   reader.hold=hold;
   for(const joined of joinedIds(hold)) readers.set(joined,reader);
  }
 }
 function offerRefusal(){
  window.dispatchEvent(new Event('console-refusal-ready'));
 }
 // The browser keeps the refusal until a page shows its reason.
 function storeRefusal(entry,reply){
  const {id,hold,path,body,hasWords,itemKey,key}=entry;
  if(!entry.keepRefusal || entry.refusalRead || shown.has(id) || shown.has(hold) || read(key)?.refusalRead) return;
  const save=reply=>localStorage.setItem(refusedPrefix+id,JSON.stringify({path,hold,body,hasWords,itemKey,reply}));
  try{save(reply);}
  catch{
   // The browser store is full. The refusal takes the space of its press, which is larger.
   try{
    localStorage.removeItem(key);
    const headers=reply.headers.filter(([name])=>name.toLowerCase()==='content-type');
    try{save({...reply,headers});}
    catch{
     const fields=new URLSearchParams(body);
     const message=!fields.has('question_id') && ['tell','question'].includes(fields.get('action')) && hasTypedWords(fields.get('words'));
     const reason=LONG_REFUSAL+(message ? KEPT_WORDS : '');
     save({status:reply.status,headers,body:JSON.stringify({reason})});
    }
   }catch{if(entry.stored) write(entry);}
  }
  if(!handlesRefusal(id) && !handlesRefusal(hold)) queueMicrotask(offerRefusal);
 }
 function refusalReason(record){
  try{
   const reason=JSON.parse(record.reply.body)?.reason;
   return typeof reason==='string' ? reason.trim() : '';
  }catch{return '';}
 }
 function refusalShown(id){
  if(!id) return;
  const reader=readers.get(id);
  const hold=reader?.hold || read(refusedPrefix+id)?.hold || id;
  const ids=joinedIds(hold,true);
  ids.add(id);
  for(const key of ids){
   shown.add(key);
   try{localStorage.removeItem(refusedPrefix+key);}catch{}
  }
  reader?.release();
 }
 function storedRefusal(id){
  const direct=read(refusedPrefix+id);
  if(direct?.reply) return {...direct,id};
  try{
   for(const key of Object.keys(localStorage)){
    if(!key.startsWith(refusedPrefix)) continue;
    const record=read(key);
    if(record?.hold===id) return {...record,id:key.slice(refusedPrefix.length)};
   }
  }catch{}
 }
 // The request and its joined hold have one reader in this window.
 function readHere(id,view){
  const entry=find(id) ?? storedRefusal(id);
  if(readers.has(id) || readers.has(entry?.hold)) return response=>response;
  let timer,received=false;
  function release(){
   view.clearTimeout(timer);
   view.removeEventListener('pagehide',release);
   for(const [key,reader] of readers) if(reader===receive) readers.delete(key);
   if(!received && view!==window) queueMicrotask(offerRefusal);
  }
  function receive(response){
   if(readers.get(id)!==receive) return response;
   received=true;
   if(response.ok || response.headers.get('X-Send-Hold-Outcome')==='undone'){release();return response;}
   // The refusal itself is the draft until the editor saves or cancels it.
   if(view.heldFetch?.itemPress?.(entry)?.edits) return response;
   timer=view.setTimeout(()=>refusalShown(id),refusalGraceMs);
   return response;
  }
  receive.release=release;
  readers.set(id,receive);
  linkHold({id,hold:entry?.hold || id});
  view.addEventListener('pagehide',release,{once:true});
  return receive;
 }
 function editMatches(id,words){
  const record=read(refusedPrefix+id);
  if(!record || record===unavailable) return false;
  try{
   const pair=JSON.parse(new URLSearchParams(record.body).get('words'));
   return Array.isArray(pair) && pair.length===2 && pair[1]===words;
  }catch{return false;}
 }
 function updateEdit(id,words){
  if(!id) return;
  const key=refusedPrefix+id,record=read(key);
  if(!record || record===unavailable) return;
  const fields=new URLSearchParams(record.body);
  try{
   const [before]=JSON.parse(fields.get('words'));
   fields.set('words',JSON.stringify([before,words]));
   localStorage.setItem(key,JSON.stringify({...record,body:fields.toString()}));
  }catch{}
 }
 function refusals(path){
  let keys;
  try{keys=Object.keys(localStorage).filter(key=>key.startsWith(refusedPrefix));}catch{return [];}
  return keys.flatMap(key=>{
   const id=key.slice(refusedPrefix.length),refused=read(key);
   if(refused?.path!==path || handlesRefusal(id) || handlesRefusal(refused.hold) || typeof refused.body!=='string') return [];
   try{
    const response=new Response(refused.reply.body,refused.reply);
    const reason=refusalReason(refused);
    return !response.ok ? [{...refused,id,response,reason}] : [];
   }catch{return [];}
  });
 }
 function takeRefusals(path){
  return refusals(path).filter(({id,hold})=>{
   if(handlesRefusal(id) || handlesRefusal(hold)) return false;
   refusalShown(id);
   return true;
  });
 }
 async function finish(entry,response){
  const outcome=response.headers.get('X-Send-Hold-Outcome');
  if(outcome==='confirmed'){
   const proof=!finalReply(entry) && (await response.clone().json()).reply;
   if(!proof){
    mark(entry);
    const reply=saved(entry);
    // Nothing proves the save, so a page that did not wait for this reply gets the words back.
    if(!finalReply(entry)) storeRefusal(entry,await replyFields(reply));
    if(!entry.pictures?.length) remove(entry);
    else{
     entry.accepted=true;
     entry.delay??=Math.max(0,Date.now()-entry.pressedAt);
     void confirm(entry);
    }
    return reply;
   }
   // The server proves the save, so this is the final reply of the press.
   response=Response.json(proof);
  }
  entry.accepted=response.ok;
  const returned=!response.ok && returnPictures(entry);
  if(outcome==='undone' && (returned || !entry.pictures?.length)){remove(entry);return response;}
  if(returned){
   const result=await response.clone().json().catch(()=>null);
   if(['draft_pending','stale_token','screenshot_expired'].includes(result?.code)) delete entry.pictures;
  }
  if(entry.pressedAt===undefined){
   remove(entry);
   return response;
  }
  entry.delay=Math.max(0,Date.now()-entry.pressedAt);
  entry.final=await replyFields(response);
  remember(entry.key,entry.final);
  if(!response.ok && outcome!=='undone') storeRefusal(entry,entry.final);
  update(entry);
  void confirm(entry,returned);
  return response;
 }
 async function result(entry,onPending){
  let missing=0,pending=0;
  for(;;){
   const headers=onPending ? {[requestHeader]:entry.hold} : {};
   const response=await exchange(entry,base+entry.hold,{cache:'no-store',headers},'result');
   const outcome=response.headers.get('X-Send-Hold-Outcome');
   if(outcome==='missing'){
    const {keep_seconds:keep}=await response.clone().json();
    const stored=read(entry.key);
    if(entry.final || stored?.final || replies.has(entry.key) ||
       entry.pressedAt && Date.now()-entry.pressedAt>keep*1000){
     const reply=saved(entry);
     entry.final??=stored?.final ?? replies.get(entry.key);
     entry.accepted=reply.ok;
     entry.keepSeconds=keep;
     settlePictures(entry,!reply.ok && returnPictures(entry));
     return reply;
    }
    if(entry.body===undefined){remove(entry);return response;}
    // The server lost this press, so no window can say that it is saved.
    update(entry,'missing');
    changed();
    if(missing) await retryAfter(delays[Math.min(missing-1,delays.length-1)]);
    missing++;
    const again=await post(entry);
    if(again.headers.get('X-Send-Hold')==='held') continue;
    return finish(entry,again);
   }
   if(response.headers.get('X-Send-Hold')!=='pending') return finish(entry,response);
   const told=onPending && await onPending(response);
   if(told) onPending=null;
   if(told===true) mark(entry,'applied');
   // The server can answer at once while a delivery waits.
   await retryAfter(Math.min(250*2**Math.min(pending++,2),delays[0]));
  }
 }
 async function deliver(entry,options,onHeld,onPending){
  if(entry.replaced) return Response.json({replaced:true});
  if(entry.refused) return saved(entry);
  if(entry.confirmed){
   if(entry.keepSeconds) sendPictures(entry);
   else{
    // An entry from an older page has no time limit. The confirmation gives it.
    entry.accepted=true;
    void confirm(entry);
   }
   return saved(entry);
  }
  if(entry.delay!==undefined){void confirm(entry);return saved(entry);}
  if(!entry.hold){
   if(onHeld) undoInThisWindow.add(entry);
   const first=await post(entry,options);
   if(!entry.hold) return finish(entry,first);
   if(onHeld){
    try{
     if(await onHeld(await first.json())){
      returnPictures(entry);
      remove(entry);
      return Response.json({outcome:'undone'},{headers:{'X-Send-Hold-Outcome':'undone'}});
     }
    }catch(error){
     running.set(entry,result(entry));
     throw error;
    }
   }
  }
  return result(entry,onPending);
 }
 function hasUndoHere(entry){return undoInThisWindow.has(active.get(entry.key));}
 // Another tab or an earlier page can still repeat an older save of this group.
 // A save that this window sends is already on its way. Send it again only after a failure.
 // Another tab can show the Undo of a held save, so that save still needs its release.
 function olderSaves(entry){
  return entry.group ? waiting().filter(older=>older.group===entry.group && older.pressedAt<entry.pressedAt &&
   !older.confirmed && (!active.has(older.key) || older.failedAt!==undefined || older.hold && !hasUndoHere(older)))
   .sort((a,b)=>a.pressedAt-b.pressedAt || a.order-b.order) : [];
 }
 function serverRuns(timeout){
  return window.fetch('/console/health',{cache:'no-store',signal:AbortSignal.timeout(timeout)}).then(answer=>answer.ok,()=>false);
 }
 // Say if the server accepted each older save, with the cause of a failure. Throw when the server gives no answer.
 async function sendOlder(saves){
  for(const older of saves){
   const {id,path,headers,body,timeout}=older;
   let {hold}=older;
   const signal=AbortSignal.timeout(timeout),post=()=>window.fetch(path,{method:'POST',headers,body,signal});
   if(!hold){
    const response=await post();
    if(response.status>=500) return {accepted:false,fault:faultOf(response)};
    if(response.headers.get('X-Send-Hold')==='held') ({hold}=await response.json());
   }
   // The server applies saves in due order, so end the Undo time. An Undo in this window stays.
   if(hold && !hasUndoHere(older)){
    let release=await window.fetch(base+hold+'/send',{method:'POST',headers:{[requestHeader]:id},signal});
    // The server did not end the Undo time: the save already runs or ended, waits for a new read of its file, or its file is damaged.
    // The server repeats no save that it knows, and the complete save replaces a damaged file.
    if(release.status===409) release=await post();
    if(release.status>=500) return {accepted:false,fault:faultOf(release)};
   }
  }
  return {accepted:true};
 }
 function send(entry,options,onHeld,onPending,view){
  entry=active.get(entry.key) ?? entry;
  let promise=running.get(entry);
  if(!promise){
   active.set(entry.key,entry);
   if(view && view!==window){
    senders.set(entry,view);
    // A closed frame never settles its own promises. Continue here without its answer.
    // Its requests never settle either, so stop them. The next attempt uses this window.
    const closing=new AbortController();
    frameSignals.set(entry,closing.signal);
    const closed=new Promise(done=>view.addEventListener('pagehide',()=>{
     senders.delete(entry);returns.delete(entry);closing.abort();done();
    },{once:true}));
    const heldView=onHeld,pendingView=onPending;
    onHeld=heldView && (reply=>Promise.race([heldView(reply),closed]));
    onPending=pendingView && (reply=>Promise.race([pendingView(reply),closed.then(()=>'closed')]));
   }
   const previous=entry.slot && slots.get(entry.slot);
   const begin=()=>deliver(entry,options,onHeld,onPending);
   promise=previous ? previous.then(begin,begin) : begin();
   running.set(entry,promise);
   if(entry.slot){
    slots.set(entry.slot,promise);
    const release=()=>{if(slots.get(entry.slot)===promise) slots.delete(entry.slot);};
    promise.then(release,release);
   }
  }
  return promise.then(response=>{
   changed();
   const copy=response.clone();
   if(entry.failedAt!==undefined) retried.add(copy);
   return copy;
  });
 }
 function resumeHold(id,seconds,onPending){
  const entry=find(id) ?? waiting().find(save=>save.hold===id);
  if(entry){
   linkHold(entry);
   return send(entry,undefined,undefined,onPending);
  }
  const refusal=storedRefusal(id);
  if(refusal?.reply){
   try{return saved({final:refusal.reply});}catch{}
  }
  if(replies.has(prefix+id)) return saved({key:prefix+id});
  return send({id,key:prefix+id,hold:id,timeout:(seconds ?? 30)*1000},undefined,undefined,onPending);
 }
 async function resume(){
  // Each frame shares this queue. Let each retry enter fetch before recovery ends.
  for(const wake of wakeups) wake();
  await Promise.resolve();
  let keys;
  try{keys=Object.keys(localStorage);}catch{return;}
  const entries=keys.filter(key=>key.startsWith(prefix) && !active.has(key))
   .map(read).filter(entry=>entry && entry!==unavailable && (window===window.top || entry.confirmed))
   .sort((a,b)=>a.pressedAt-b.pressedAt || a.order-b.order);
  for(const entry of entries) void send(entry);
 }
 // A sequence can read a hold before the page resumes its sends.
 for(const entry of waiting()) if(entry.refusalRead) shown.add(entry.hold || entry.id);
 addEventListener('online',resume);
 addEventListener('pageshow',resume);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden) resume();});
 window.saveOutbox={start,send,readHere,refusals,handlesRefusal,refusalShown,editMatches,updateEdit,
  wasRetried:response=>retried.has(response),resumeHold,has:id=>Boolean(find(id) || replies.has(prefix+id) || storedRefusal(id)),
  resume,takeRefusals,active,lastPress,waiting,unanswered,openDraftStore,draftTransaction,describe,stage,discardPictures,pictureFile};
 if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',resume,{once:true});
 else resume();
})();
'''.replace("HOLD_PATH", repr(send_hold.HOLD_PATH)).replace("REQUEST_HEADER", repr(send_hold.REQUEST_HEADER)).replace(
    "OLDER_HEADER", repr(send_hold.OLDER_HEADER)).replace("FAULT_HEADER", repr(save_fault.HEADER)).replace(
    "UNREADABLE_SAVE", json.dumps(UNREADABLE_SAVE)).replace("UNCONFIRMED_SAVE", json.dumps(UNCONFIRMED_SAVE)).replace(
    "LONG_REFUSAL", json.dumps(LONG_REFUSAL)).replace("KEPT_WORDS", json.dumps(KEPT_WORDS))
