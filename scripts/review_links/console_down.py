"""Show a confirmed console outage over the open pages."""

import json

from scripts.lib import conf, user_zone


STYLE = """
#console-down{position:fixed;inset:0;width:100%;height:100%;max-width:none;max-height:none;
 margin:0;border:0;padding:14px;background:var(--page);color:var(--text);font:17px/1.5 system-ui;
 overflow-wrap:anywhere}
@media(prefers-color-scheme:dark){
 #console-down{background:#121211;color:#f0efec;--muted:#a3a19e;--border:#3b3a37}
}
#console-down h2{font-size:26px;margin:0 0 37px}
#console-down h3{font-size:23px;margin:0}
#console-down p{font-size:19px;margin:6px 0 26px}
#console-down dl{max-width:900px;border-top:1px solid var(--border);margin:0;padding-top:23px}
#console-down dl>div:not([hidden]){display:grid;grid-template-columns:221px 1fr;margin-bottom:18px}
#console-down dt{color:var(--muted)}
#console-down dd{margin:0}
#console-down p[data-when=no_network]{margin-bottom:0}
#console-down[data-cause=no_answer] dl>div:not([hidden]){grid-template-columns:240px 1fr}
@media(max-width:640px){
 #console-down dl>div:not([hidden]){display:block}
 #console-down dt{margin-bottom:4px}
}
#console-down[data-cause=console_down] [data-when]:not([data-when~=console_down]),
#console-down[data-cause=no_network] [data-when]:not([data-when~=no_network]),
#console-down[data-cause=no_answer] [data-when]:not([data-when~=no_answer]),
#console-down[data-cause=no_network] dl:has(>#down-press[hidden]){display:none}
"""

# `data-cause` on the dialog selects the text. `data-when` names the causes that show an element.
VIEW = """
<dialog id="console-down" aria-labelledby="down-since">
<h2>The Studio</h2>
<h3 id="down-since"><span data-when="console_down">The console is down</span>\
<span data-when="no_network no_answer">This device cannot reach the console</span> since <span id="down-since-time"></span></h3>
<p data-when="console_down">You do not need to do anything. This page opens again by itself.</p>
<p data-when="no_network">This device has no network.</p>
<p data-when="no_network no_answer">This page opens again by itself when this device reaches the console.</p>
<dl>
<div data-when="console_down no_answer"><dt>Repair</dt><dd>\
<span data-when="console_down"><b>builds</b> gets an alert at once and repairs it.</span>\
<span data-when="no_answer">If the console is down, <b>builds</b> gets an alert and repairs it.</span></dd></div>
<div id="down-press" hidden><dt>Your last press</dt><dd><b></b><span></span><br>
This browser keeps it and sends it when the console is back.</dd></div>
<div data-when="console_down no_answer"><dt><span data-when="console_down">Still down</span>\
<span data-when="no_answer">Still no answer</span> at <span id="down-ask-time"></span></dt><dd>Ask in the <b>builds</b> tab in Herdr. That tab works without the console.</dd></div>
</dl>
</dialog>
"""


def script(settings: conf.ConfigRead) -> str:
    return (SCRIPT.replace("USER_ZONE", json.dumps(user_zone.user_zone_name()))
            .replace("AFTER_MS", str(settings.whole("console_down.after_seconds") * 1000))
            .replace("NO_ANSWER_MS", str(settings.whole("console_down.no_answer_seconds") * 1000))
            .replace("ASK_MS", str(settings.whole("console_down.ask_minutes") * 60000))
            .replace("PAGE_MS", str(settings.whole("page_request_timeout_seconds") * 1000)))


SCRIPT = r"""
const outage = (() => {
  const dialog = document.getElementById('console-down');
  dialog.addEventListener('cancel', event => event.preventDefault());
  const clock = new Intl.DateTimeFormat('en-US', {timeZone:USER_ZONE, hourCycle:'h23',
    hour:'2-digit', minute:'2-digit', timeZoneName:'short'});
  function time(at) {
    const parts = Object.fromEntries(clock.formatToParts(at).map(part => [part.type,part.value]));
    const zone = parts.timeZoneName.replace(/^GMT([+-])(\d+)(?::(\d+))?$/,
      (_,sign,h,m) => sign+h.padStart(2,'0')+(m || ''));
    return parts.hour+':'+parts.minute+' '+zone;
  }
  function updateTimes(since) {
    dialog.querySelector('#down-since-time').textContent = time(since);
    dialog.querySelector('#down-ask-time').textContent = time(since+ASK_MS);
  }
  function updatePress() {
    const press = dialog.querySelector('#down-press');
    const last = saveOutbox.lastPress();
    press.hidden = !last;
    if (last) {
      press.querySelector('b').textContent = last.button;
      press.querySelector('span').textContent = ' on “'+last.item+'”'+
        (last.hasWords ? ', with your words' : '')+', at '+time(last.pressedAt)+'.';
    }
  }
  addEventListener('console-save-changed', () => { if (dialog.open) updatePress(); });

  // Keep the original fetch so the health read cannot start another page check.
  const health = window.fetch.bind(window);
  const retry = Number(shell.dataset.frameRetrySeconds)*1000;
  const reads = new Set();
  let current;
  let answeredAt = 0;
  function setCause(cause) {
    const wasDown = dialog.dataset.cause === 'console_down';
    dialog.dataset.cause = cause;
    if (dialog.open && wasDown !== (cause === 'console_down')) {
      // The old time does not prove the new title. A save that failed before now cannot bring it back.
      current.since = answeredAt = Date.now();
      updateTimes(current.since);
    }
  }
  function noAnswer() {
    setCause(navigator.onLine ? 'no_answer' : 'no_network');
  }
  addEventListener('online', noAnswer);
  addEventListener('offline', noAnswer);
  // A read that began before the last console_down answer cannot replace that answer.
  function failedRead(check, request) {
    if (current === check && !(request.startedAt < check.downAnsweredAt)) noAnswer();
  }
  async function clear() {
    answeredAt = Date.now();
    if (!current) return;
    clearTimeout(current.next);
    clearInterval(current.repeat);
    clearTimeout(current.show);
    for (const read of reads) {
      if (read.silent) read.controller.abort();
    }
    current = undefined;
    if (dialog.open) {
      await saveOutbox.resume();
      dialog.close();
    }
  }
  function display(check) {
    if (current !== check || dialog.open) return;
    updateTimes(check.since);
    updatePress();
    dialog.showModal();
    clearTimeout(check.next);
    check.repeat = setInterval(() => read(check),retry);
  }
  function failed(check, silent) {
    if (current !== check || dialog.open) return;
    const now = Date.now();
    // A silent read started when the wait began.
    check.since ??= silent ? now-NO_ANSWER_MS : now;
    if (silent) {
      check.countFrom = now;
      clearTimeout(check.show);
      check.show = setTimeout(() => display(check),AFTER_MS);
      void read(check);
      return;
    }
    check.countFrom ??= now;
    const remaining = check.countFrom+AFTER_MS-now;
    if (remaining <= 0) return display(check);
    check.next = setTimeout(() => read(check),Math.min(retry,remaining));
  }
  async function read(check) {
    if (current !== check) return;
    if (reads.size >= 2) {
      if (!dialog.open) check.next = setTimeout(() => read(check),retry);
      return;
    }
    const request = {controller:new AbortController(),silent:false,startedAt:performance.now()};
    reads.add(request);
    const timer = setTimeout(() => {
      request.silent = true;
      // Retain the first connection for a late reply. Replace only a silent retry.
      if (current !== check || reads.values().next().value !== request) {
        request.controller.abort();
        reads.delete(request);
      }
      failedRead(check,request);
      failed(check,true);
    }, NO_ANSWER_MS);
    try {
      const response = await health('/console/health',{cache:'no-store',signal:request.controller.signal});
      if (response.status === 200 || response.status === 404) return clear();
      const answer = response.status === 503 && await response.json();
      if (answer?.code !== 'console_down') {
        if (current === check && !dialog.open) void clear();
        return;
      }
      if (current === check) {
        check.downAnsweredAt = performance.now();
        setCause(answer.code);
      }
    } catch { failedRead(check,request); }
    finally {
      clearTimeout(timer);
      reads.delete(request);
    }
    if (!request.silent) failed(check,false);
  }
  function check() {
    if (!current) {
      current = {};
      void read(current);
    }
  }
  addEventListener('console-save-failed', ({detail}) => {
    check();
    // A save can fail before the last answer of the console. That time is not in this outage.
    if (detail?.failedAt > answeredAt && (!current.since || detail.failedAt < current.since)) {
      current.since = detail.failedAt;
      if (dialog.open) updateTimes(current.since);
    }
  });
  function watch(request) {
    const timer = setTimeout(check,PAGE_MS);
    return request.then(response => {
      clearTimeout(timer);
      if (response.status >= 500) check();
      return response;
    }, error => {
      clearTimeout(timer);
      if (error.name !== 'AbortError') check();
      throw error;
    });
  }
  return {check,watch,watchLoad: () => setTimeout(check,PAGE_MS)};
})();
"""
