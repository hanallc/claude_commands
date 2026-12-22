"""Keep a browser save until the server confirms the result."""

from scripts.review_links import send_hold

SCRIPT = r'''window.saveOutbox || (() => {
 const prefix='console-save:',base=HOLD_PATH+'/',requestHeader=REQUEST_HEADER;
 const delays=[1000,2000,5000,10000,15000];
 const wakeups=new Set();
 let consoleView=window;
 try{if(window.top.saveOutbox) consoleView=window.top;}catch{}
 const active=consoleView.saveOutbox?.active ?? new Map();
 const localKeys=new Set();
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
 addEventListener('pagehide',()=>{
  if(consoleView===window) return;
  for(const key of localKeys) active.delete(key);
  consoleView.setTimeout(consoleView.saveOutbox.resume,0);
 });
 function write(entry){
  try{localStorage.setItem(entry.key,JSON.stringify(entry));return true;}
  catch{return false;}
 }
 function read(key){
  try{return JSON.parse(localStorage.getItem(key));}catch{return null;}
 }
 function update(entry){
  if(entry.key && read(entry.key)) write(entry);
 }
 function remove(entry){
  if(!entry.key) return;
  for(const row of entry.pictures ?? []) forgetPicture(row);
  active.delete(entry.key);localKeys.delete(entry.key);
  try{localStorage.removeItem(entry.key);}catch{}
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
   let code;
   try{
    const timeout=AbortSignal.timeout(entry.timeout);
    const signal=!attempt && initialSignal ? AbortSignal.any([initialSignal,timeout]) : timeout;
    const response=await fetch(url,{...options,signal,keepalive:!attempt && Boolean(options.keepalive)});
    const state=response.headers.get('X-Send-Hold');
    if(stage==='confirm'){
     if(response.status===404 || response.ok && state!=='pending') return response;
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
      const fresh=await fetch(entry.path+query,{cache:'no-store',signal:AbortSignal.timeout(entry.timeout),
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
     }else if(response.status<500 || stage==='result' && code!=='console_down' && reply?.send_failure)
      return response;
    }
   }catch{}
   if(stage!=='picture') failed(entry,code);
   await retryAfter(delays[Math.min(attempt,delays.length-1)]);
  }
 }
 function start(id,url,headers,body,item,button,seconds){
  const path=new URL(url,location.href);
  const batch=staged.get(id) ?? window.takePastedPictures?.(body);
  staged.delete(id);
  if(batch) headers.set('X-Save-Pictures',encodeURIComponent(JSON.stringify(
   batch.rows.map(({id,name,number,count})=>({id,name,number,count})))));
  const entry={id,key:prefix+id+'-'+crypto.getRandomValues(new Uint32Array(1))[0],
   path:path.pathname+path.search,headers:[...headers],body,item,button,pressedAt:Date.now(),
   stored:true,timeout:(seconds ?? 30)*1000};
  active.set(entry.key,entry);
  localKeys.add(entry.key);
  if(batch) entry.pictures=batch.rows;
  entry.stored=write(entry);
  if(batch) for(const row of batch.rows){
   const file=batch.pictures[row.number-1];
   if(!file) continue;
   files.set(row.id,file);
   void draftTransaction('readwrite',store=>store.put({...row,request:id,file},row.id)).catch(()=>{});
  }
  return entry;
 }
 async function post(entry,url=entry.path,options={}){
  const response=await exchange(entry,url,{method:'POST',headers:entry.headers,body:entry.body,...options},'post',options.signal);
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
  entry.delay??=Math.max(0,Date.now()-entry.pressedAt);
  update(entry);
  await exchange(entry,base+(entry.hold || entry.id)+'/confirm',{method:'POST',
   headers:{[requestHeader]:entry.id,'X-Save-Pressed-Ms':String(entry.pressedAt),
            'X-Save-Delay-Ms':String(entry.delay)}},'confirm');
  if(!entry.accepted || !entry.pictures?.length){remove(entry);return;}
  entry.confirmed=true;
  update(entry);
  sendPictures(entry);
 }
 async function result(entry,onPending){
  let missing=0;
  for(;;){
   const headers=onPending ? {[requestHeader]:entry.hold} : {};
   const response=await exchange(entry,base+entry.hold,{cache:'no-store',headers},'result');
   const outcome=response.headers.get('X-Send-Hold-Outcome');
   if(outcome==='undone'){remove(entry);return response;}
   if(outcome==='missing'){
    // Another tab can confirm the result while this tab reads it.
    if(entry.body===undefined || entry.stored && !read(entry.key)){
     remove(entry);
     return response;
    }
    if(missing) await retryAfter(delays[Math.min(missing-1,delays.length-1)]);
    missing++;
    const again=await post(entry);
    if(again.headers.get('X-Send-Hold')==='held') continue;
    await confirm(entry);
    return again;
   }
   if(response.headers.get('X-Send-Hold')!=='pending'){
    entry.accepted=response.ok;
    await confirm(entry);
    return response;
   }
   if(onPending && await onPending(response)) onPending=null;
  }
 }
 async function recover(entry){
  active.set(entry.key,entry);
  if(entry.confirmed) return sendPictures(entry);
  if(entry.delay!==undefined) return confirm(entry);
  if(!entry.hold) await post(entry);
  if(entry.hold) return result(entry);
  return confirm(entry);
 }
 function resume(){
  for(const wake of wakeups) wake();
  if(window!==window.top) return;
  let keys;
  try{keys=Object.keys(localStorage);}catch{return;}
  for(const key of keys){
   if(!key.startsWith(prefix) || active.has(key)) continue;
   const entry=read(key);
   if(entry) void recover(entry);
  }
 }
 addEventListener('online',resume);
 addEventListener('pageshow',resume);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden) resume();});
 window.saveOutbox={start,post,result,confirm,remove,resume,active,draftTransaction,describe,stage};
 if(window===window.top) resume();
})();
'''.replace("HOLD_PATH", repr(send_hold.HOLD_PATH)).replace("REQUEST_HEADER", repr(send_hold.REQUEST_HEADER))
