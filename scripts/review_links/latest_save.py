"""The shared client path for an async page action (List 3134)."""

SCRIPT = r'''// List 3134 (nate): each page action is async. The control shows the choice at the press, and the save runs after it.
// The saves of one control go in order, and the newest choice wins. A failed save shows the saved state again.
// send gives the saved state; failed shows the failure. choose.saved records a change that the server made.
function pageLatestSave({saved,show,send,failed}){
 let confirmed=saved,wanted,queued=false,running=false;
 async function run(){
  running=true;
  while(queued){
   queued=false;
   try{confirmed=await send(wanted);if(!queued) show(confirmed);}
   catch(failure){if(!queued){show(confirmed);failed(failure);}}
  }
  running=false;
 }
 const choose=value=>{
  wanted=value;queued=true;show(value);
  if(!running) void run();
 };
 // A change that the server made by itself, such as an Undo, becomes the saved state.
 choose.saved=value=>{confirmed=value;if(!running) show(value);};
 return choose;
}
'''
