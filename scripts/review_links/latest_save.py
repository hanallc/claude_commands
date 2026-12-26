"""Show the latest choice while the outbox sends the choices in order."""

SCRIPT = r'''function pageLatestSave({saved,show,send,failed}){
 let confirmed=saved,latest=0,pending=false;
 const choose=async value=>{
  const press=++latest;
  pending=true;
  show(value);
  try{
   const result=await send(value);
   if(result?.replaced) return;
   confirmed=result;
   if(press===latest) show(confirmed);
  }catch(failure){
   if(press===latest){show(confirmed);failed(failure);}
  }finally{
   if(press===latest) pending=false;
  }
 };
 choose.saved=value=>{confirmed=value;if(!pending) show(value);};
 return choose;
}
'''
