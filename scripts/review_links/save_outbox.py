"""Keep a browser save until the server confirms the result."""

from scripts.review_links import send_hold

SCRIPT = r'''window.saveOutbox || (() => {
 const prefix='console-save:',base=HOLD_PATH+'/',requestHeader=REQUEST_HEADER;
 const delays=[1000,2000,5000,10000,15000];
 const wakeups=new Set();
 let consoleView=window;
 try{if(window.top.saveOutbox) consoleView=window.top;}catch{}
 if(consoleView!==window){
  window.saveOutbox=consoleView.saveOutbox;
  addEventListener('pageshow',saveOutbox.resume);
  return;
 }
 const active=new Map(),running=new WeakMap(),slots=new Map();
 const replies=new Map(),senders=new WeakMap();
 function sender(entry){return senders.get(entry) || window;}
 const canceled=new WeakSet();
 const unavailable=Symbol('storage unavailable');
 const keepMs=KEEP_MS;
 let order=0;
 const staged=new Map(),files=new Map();
 let draftDatabase;
 function draftTransaction(mode,action){
  draftDatabase ||= new Promise((resolve,reject)=>{
   const request=indexedDB.open('console.new-item',1);
   request.onupgradeneeded=()=>request.result.createObjectStore('submitted');
   request.onsuccess=()=>resolve(request.result);
   request.onerror=()=>reject(request.error);
  });
  return draftDatabase.then(database=>new Promise((resolve,reject)=>{
   const transaction=database.transaction('submitted',mode);
   const request=action(transaction.objectStore('submitted'));
   transaction.oncomplete=()=>resolve(request.result);
   transaction.onabort=()=>reject(transaction.error);
  }));
 }
 function describe(pictures,limit){
  return pictures.map((file,index)=>({
   id:Array.from(crypto.getRandomValues(new Uint8Array(12)),byte=>byte.toString(16).padStart(2,'0')).join(''),
   name:file.name || 'Picture '+(index+1),number:index+1,count:pictures.length,
   type:file.type,tooLarge:file.size>limit
  }));
 }
 function stage(id,rows,pictures){
  if(rows?.length) staged.set(id,{rows,pictures});
 }
 function forgetPicture(row){
  files.delete(row.id);
  void draftTransaction('readwrite',store=>store.delete(row.id)).catch(()=>{});
 }
 async function sendPicture(entry,row){
  const hold=entry.hold || entry.id;
  const url='/console/save-picture?'+new URLSearchParams({hold,id:row.id,name:row.name});
  const headers={'Content-Type':row.type || 'application/octet-stream'};
  let body=new Uint8Array();
  if(row.tooLarge) headers['X-Picture-Too-Large']='1';
  else try{
   const file=files.get(row.id) ?? (await draftTransaction('readonly',store=>store.get(row.id)))?.file;
   if(file) body=await file.arrayBuffer();
  }catch{} // An empty body asks the server to name the unreadable picture.
  await exchange(entry,url,{method:'POST',headers,body},'picture');
  forgetPicture(row);
  entry.pictures=entry.pictures.filter(other=>other.id!==row.id);
  if(entry.pictures.length) update(entry);
  else remove(entry);
 }
 function sendPictures(entry){
  // Return the words receipt to the page before starting the uploads.
  setTimeout(()=>{for(const row of entry.pictures) void sendPicture(entry,row);},0);
 }
 function changed(){window.dispatchEvent(new Event('console-save-changed'));}
 function lastPress(){
  let last;
  try{
   for(const key of Object.keys(localStorage)){
    if(!key.startsWith(prefix)) continue;
    const entry=read(key);
    if(!entry?.stored || !entry.pressedAt) continue;
    if(!last || entry.pressedAt>last.pressedAt ||
       entry.pressedAt===last.pressedAt && entry.order>last.order) last=entry;
   }
  }catch{}
  return last;
 }
 function write(entry){
  try{localStorage.setItem(entry.key,JSON.stringify(entry));return true;}
  catch{return false;}
 }
 function read(key){
  try{return JSON.parse(localStorage.getItem(key));}catch{return unavailable;}
 }
 function update(entry){
  if(!entry.stored) return;
  const saved=read(entry.key);
  if(saved && saved!==unavailable && !saved.final) write(entry);
  else if(saved?.final && entry.final && entry.confirmed) write(entry);
 }
 function remove(entry){
  if(!entry.key) return;
  for(const row of entry.pictures ?? []) forgetPicture(row);
  active.delete(entry.key);
  senders.delete(entry);
  if(!entry.stored || read(entry.key)===unavailable) return;
  try{localStorage.removeItem(entry.key);changed();}catch{}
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
  for(let attempt=0;;attempt++){
   if(stage==='post' && canceled.has(entry)){
    remove(entry);
    throw new DOMException('Canceled','AbortError');
   }
   let code;
   try{
    const timeout=AbortSignal.timeout(entry.timeout);
    const signal=!attempt && initialSignal ? AbortSignal.any([initialSignal,timeout]) : timeout;
    const response=await sender(entry).fetch(url,{...options,signal,keepalive:!attempt && Boolean(options.keepalive)});
    const state=response.headers.get('X-Send-Hold');
    const outcome=response.headers.get('X-Send-Hold-Outcome');
    if(stage==='confirm'){
     if(response.status===404 && ['missing','undone','confirmed'].includes(outcome) ||
        response.ok && response.status!==202 && state!=='pending') return response;
     if(state==='pending'){
      await retryAfter(delays[Math.min(attempt,delays.length-1)]);
      continue;
     }
    }else{
     // Fetch can resolve before the last byte arrives.
     const body=await response.clone().text();
     const json=state==='held' || state==='pending' || response.headers.get('Content-Type')?.includes('application/json');
     const reply=json && response.status!==204 ? JSON.parse(body) : null;
     code=reply?.code;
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
     if(stage==='picture'){
      if(response.status===200) return response;
     }else if(response.status<500){
      if(stage==='result' && state==='pending' && response.status===202) return response;
      if(stage==='post' && state==='held') return response;
      if(response.status!==202 && (stage!=='result' ||
         ['result','confirmed','missing','undone'].includes(outcome))) return response;
      if(response.status===202){
       await retryAfter(delays[Math.min(attempt,delays.length-1)]);
       continue;
      }
     }
    }
   }catch{}
   if(stage!=='picture') failed(entry,code);
   await retryAfter(delays[Math.min(attempt,delays.length-1)]);
  }
 }
 function cancelRetry(id){
  const entry=active.get(prefix+id);
  if(entry && !entry.hold && !entry.final) canceled.add(entry);
 }
 function find(id){
  const key=prefix+id;
  if(active.has(key)) return active.get(key);
  const entry=read(key);
  return entry===unavailable ? undefined : entry;
 }
 function start(id,url,headers,body,item,button,seconds,slot,replace,pasted,hasWords){
  const key=prefix+id;
  const existing=active.get(key) ?? read(key);
  if(existing && existing!==unavailable){staged.delete(id);return existing;}
  const path=new URL(url,location.href);
  const batch=staged.get(id) ?? pasted;
  staged.delete(id);
  if(batch) headers.set('X-Save-Pictures',encodeURIComponent(JSON.stringify(
   batch.rows.map(({id,name,number,count})=>({id,name,number,count})))));
  const entry={id,key,slot,order:++order,
   path:path.pathname+path.search,headers:[...headers],body,item,button,hasWords,pressedAt:Date.now(),
   stored:true,timeout:(seconds ?? 30)*1000};
  active.set(entry.key,entry);

  if(batch) entry.pictures=batch.rows;
  entry.stored=existing!==unavailable && write(entry);
  if(entry.stored) changed();
  if(slot && replace){
   for(const older of active.values()){
    if(older!==entry && older.slot===slot && !older.sent && (!older.stored || entry.stored && read(older.key)!==unavailable)){
     older.replaced=true;
     remove(older);
    }
   }
  }
  if(batch) for(const row of batch.rows){
   const file=batch.pictures[row.number-1];
   if(!file) continue;
   files.set(row.id,file);
   void draftTransaction('readwrite',store=>store.put({...row,request:id,file},row.id)).catch(()=>{});
  }
  return entry;
 }
 async function post(entry,options={}){
  entry.sent=true;
  update(entry);
  const response=await exchange(entry,entry.path,{...options,method:'POST',headers:entry.headers,body:entry.body},'post',options.signal);
  entry.accepted=response.ok;
  if(entry.pictures && !response.ok){
   const result=await response.clone().json().catch(()=>null);
   if(['draft_pending','stale_token','screenshot_expired'].includes(result?.code)) delete entry.pictures;
  }
  if(response.headers.get('X-Send-Hold')==='held'){
   entry.hold=(await response.clone().json()).hold;
   update(entry);
  }
  return response;
 }
 async function confirm(entry){
  await exchange(entry,base+(entry.hold || entry.id)+'/confirm',{method:'POST',
   headers:{[requestHeader]:entry.id,'X-Save-Pressed-Ms':String(entry.pressedAt),
            'X-Save-Delay-Ms':String(entry.delay)}},'confirm');
  if(!entry.accepted || !entry.pictures?.length){remove(entry);return;}
  entry.confirmed=true;
  update(entry);
  sendPictures(entry);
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
  }catch{}
 });
 function saved(entry){
  const reply=entry.final || read(entry.key)?.final || replies.get(entry.key);
  return reply ? new Response(reply.body,reply) :
   Response.json({state:'saved',kept:true,applied:true,detail_unavailable:true});
 }
 async function finish(entry,response){
  const outcome=response.headers.get('X-Send-Hold-Outcome');
  if(outcome==='undone'){remove(entry);return response;}
  if(outcome==='confirmed'){
   const reply=saved(entry);
   entry.accepted=true;
   if(entry.pictures?.length) sendPictures(entry);
   else remove(entry);
   return reply;
  }
  entry.accepted=response.ok;
  if(entry.pressedAt===undefined){
   remove(entry);
   return response;
  }
  entry.delay=Math.max(0,Date.now()-entry.pressedAt);
  entry.final={status:response.status,headers:[...response.headers],
   body:response.body===null ? null : await response.clone().text()};
  remember(entry.key,entry.final);
  update(entry);
  void confirm(entry);
  return response;
 }
 async function result(entry,onPending){
  let missing=0;
  for(;;){
   const headers=onPending ? {[requestHeader]:entry.hold} : {};
   const response=await exchange(entry,base+entry.hold,{cache:'no-store',headers},'result');
   const outcome=response.headers.get('X-Send-Hold-Outcome');
   if(outcome==='missing'){
    const stored=read(entry.key);
    if(entry.final || stored?.final || replies.has(entry.key) ||
       entry.pressedAt && Date.now()-entry.pressedAt>keepMs){
     const reply=saved(entry);
     remove(entry);
     return reply;
    }
    if(entry.body===undefined){remove(entry);return response;}
    if(missing) await retryAfter(delays[Math.min(missing-1,delays.length-1)]);
    missing++;
    const again=await post(entry);
    if(again.headers.get('X-Send-Hold')==='held') continue;
    return finish(entry,again);
   }
   if(response.headers.get('X-Send-Hold')!=='pending') return finish(entry,response);
   if(onPending && await onPending(response)) onPending=null;
  }
 }
 async function deliver(entry,options,onHeld,onPending){
  if(entry.replaced) return Response.json({replaced:true});
  if(entry.confirmed){sendPictures(entry);return saved(entry);}
  if(entry.delay!==undefined){void confirm(entry);return saved(entry);}
  if(!entry.hold){
   const first=await post(entry,options);
   if(!entry.hold) return finish(entry,first);
   if(onHeld){
    try{
     if(await onHeld(await first.json())){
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
 function send(entry,options,onHeld,onPending,view){
  entry=active.get(entry.key) ?? entry;
  let promise=running.get(entry);
  if(!promise){
   active.set(entry.key,entry);
   if(view && view!==window){
    senders.set(entry,view);
    // A closed frame never settles its own promises. Continue here without its answer.
    const closed=new Promise(done=>view.addEventListener('pagehide',()=>{senders.delete(entry);done();},{once:true}));
    const heldView=onHeld,pendingView=onPending;
    onHeld=heldView && (reply=>Promise.race([heldView(reply),closed]));
    onPending=pendingView && (reply=>Promise.race([pendingView(reply),closed.then(()=>true)]));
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
  return promise.then(response=>response.clone());
 }
 function resumeHold(id,seconds,onPending){
  const entry=find(id);
  if(entry) return send(entry,undefined,undefined,onPending);
  if(replies.has(prefix+id)) return saved({key:prefix+id});
  return send({id,key:prefix+id,hold:id,timeout:(seconds ?? 30)*1000},undefined,undefined,onPending);
 }
 async function resume(){
  // Each frame shares this queue. Let each retry enter fetch before recovery ends.
  for(const wake of wakeups) wake();
  await Promise.resolve();
  if(window!==window.top) return;
  let keys;
  try{keys=Object.keys(localStorage);}catch{return;}
  const entries=keys.filter(key=>key.startsWith(prefix) && !active.has(key))
   .map(read).filter(entry=>entry && entry!==unavailable)
   .sort((a,b)=>a.pressedAt-b.pressedAt || a.order-b.order);
  for(const entry of entries) void send(entry);
 }
 addEventListener('online',resume);
 addEventListener('pageshow',resume);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden) resume();});
 window.saveOutbox={start,send,cancelRetry,resumeHold,has:id=>Boolean(find(id) || replies.has(prefix+id)),resume,active,lastPress,draftTransaction,describe,stage};
 if(window===window.top){
  if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',resume,{once:true});
  else resume();
 }
})();
'''.replace("KEEP_MS", str(send_hold.result_keep_seconds()*1000)).replace("HOLD_PATH", repr(send_hold.HOLD_PATH)).replace("REQUEST_HEADER", repr(send_hold.REQUEST_HEADER))
