"""Exercise browser recovery against a separate loopback server for each case."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast, final, override
from urllib.parse import parse_qs, urlsplit

from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import latest_save, new_item_dialog, page_frame, save_fault, save_outbox, send_hold
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox, write_workflow_fixture

SEND = r"""
const field=document.querySelector('textarea');
field.value='These words must survive.';
const save=heldFetch('/answer?item=7',{method:'POST',body:new URLSearchParams({words:field.value}),
 headers:{'X-Action':'answer'},itemName:'L7',buttonName:'Answer'},null);
save.then(async response=>{
 if((await response.json()).saved) field.value='';
},error=>{if(error instanceof SendUndone) document.title='undone';});
"""

FAST_REFUSAL = r"""
const setPageTimer=window.setTimeout;
window.setTimeout=(run,ms,...args)=>setPageTimer(run,ms===5000 ? 0 : ms,...args);
"""

OUTAGE = r"""
const now=Date.now;
let elapsed=0;
Date.now=()=>now()+elapsed;
const later=window.setTimeout;
window.setTimeout=(callback,ms,...args)=>{
 elapsed+=ms;
 return later(callback,0,...args);
};
const failures=[];
addEventListener('console-save-failed',event=>{
 failures.push(event.detail);
 document.body.dataset.failures=JSON.stringify(failures);
});
"""


# Mark the page when the clock of OUTAGE passes 120 seconds.
MARK_END = """
const wait=window.setTimeout;
window.setTimeout=(...args)=>{
 const timer=wait(...args);
 if(elapsed>120000) document.body.dataset.ended='1';
 return timer;
};
"""


@final
class SaveOutboxTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.origin = ""
        self.pages: dict[str, str] = {}
        self.lock = threading.Lock()
        self.applications: dict[str, list[bytes]] = {}
        self.completed: set[str] = set()
        self.confirmed_reply = '{"hold_state":"confirmed","reply":{"saved":true}}'
        self.replies: dict[str, bytes] = {}
        self.pending = False
        self.reads = 0
        self.posts: list[tuple[str, str, bytes, str]] = []
        self.confirmations: list[tuple[str, int, int]] = []
        self.first = threading.Event()
        self.confirmed = threading.Event()
        self.release = threading.Event()
        self.second = threading.Event()
        self.outages = 0
        self.faults = 0
        self.lose_answer = False
        self.lose_confirm = False
        self.undo = False
        self.block_first = False
        self.block_result = False
        self.reading = threading.Event()
        self.manifest = ""
        self.uploads: dict[str, list[tuple[str, str, bytes, str]]] = {}
        self.hanging = threading.Event()
        self.without_storage = False
        self.pending_reads = 0
        self.failed_reads = 0
        self.applied_reads = 0
        self.refuse_pictures = False
        self.keep_seconds = send_hold.result_keep_seconds()
        self.refusals = threading.Semaphore(0)
        self.screen_refusals = threading.Semaphore(0)
        self.page_copies: list[dict[str, object]] = []
        self.copy_sent = threading.Event()
        self.image_reads = 0
        self.fail_image = False
        self.capture_key = ""
        self.no_copy: list[str] = []

    def apply(self, request: str, body: bytes) -> None:
        with self.lock:
            if request in self.replies:
                return
            self.applications.setdefault(request, []).append(body)
            self.replies[request] = body

    @property
    def browser(self) -> MarionetteFirefox:
        return shared_firefox()

    @override
    def setUp(self) -> None:
        case = self

        class Fixture(BaseHTTPRequestHandler):
            def reply(self, content: str, status: int = 200, state: str = "", outcome: str = "", fault: str = "") -> None:
                self.send_response(status)
                if fault:
                    self.send_header(save_fault.HEADER, fault)
                self.send_header("Content-Type", "text/html" if content.startswith("<") else "application/json")
                if outcome:
                    self.send_header("X-Send-Hold-Outcome", outcome)
                if state:
                    self.send_header("X-Send-Hold", state)
                self.end_headers()
                _ = self.wfile.write(content.encode())

            def do_GET(self) -> None:
                if self.path.startswith("/send-hold/"):
                    request = self.path.split("/")[-1]
                    case.reads += 1
                    if case.block_result and case.reads == 1:
                        case.reading.set()
                        _ = case.release.wait(30)
                        return
                    if case.reads <= case.failed_reads:
                        self.reply('{"pending":true,"save_failed":true}', 202, "pending", fault="disk_full")
                    elif case.reads <= case.applied_reads:
                        self.reply('{"pending":true,"save_applied":true}', 202, "pending")
                    elif case.reads <= case.pending_reads:
                        self.reply('{"pending":true}', 202, "pending")
                    elif request in case.completed:
                        self.reply(case.confirmed_reply, 404, outcome="confirmed")
                    elif request not in case.replies:
                        self.reply(json.dumps({"keep_seconds": case.keep_seconds}), 404, outcome="missing")
                    elif case.pending and case.reads == 1:
                        self.reply("{}", 403)
                    elif case.pending and case.reads == 2:
                        self.reply('{"pending":true}', 202, "pending")
                    else:
                        self.reply('{"saved":true}', outcome="result")
                elif "capture_key=" in self.path:
                    case.image_reads += 1
                    self.reply("snapshot", 404 if case.fail_image else (202, 404, 200)[min(case.image_reads, 3) - 1])
                elif self.path.startswith("/console/review/new-item"):
                    self.reply('{"token":"fresh","page_owner":"owner","recipients":[{"id":"owner","name":"sdlc","proposal":true}]}')
                else:
                    self.reply(case.pages.get(self.path, "<html></html>"))

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path == "/console/review/new-item":
                    fields = cast(dict[str, object], json.loads(body))
                    if "page_capture" in fields:
                        case.page_copies.append(fields)
                        self.reply("{}", 503 if case.refuse_pictures or len(case.page_copies) == 1 else 202)
                        case.copy_sent.set()
                        return
                    if not fields.get("request_id"):
                        self.reply("{}")
                        return
                    request = self.headers["X-Undo-Request"]
                    case.posts.append((request, self.headers["Content-Type"], body, "New item"))
                    case.capture_key = self.headers.get("X-Save-Page-Copy", "")
                    case.first.set()
                    _ = case.release.wait(10)
                    case.apply(request, body)
                    self.reply('{"id":"Q1"}')
                elif self.path == "/console/studio/new-item":
                    request = self.headers["X-Undo-Request"]
                    case.posts.append((request, self.headers["Content-Type"], body, "New item"))
                    if json.loads(body)["token"] != "fresh":
                        self.reply('{"code":"stale_token"}', 403)
                    else:
                        case.apply(request, body)
                        self.reply('{"saved":true}')
                elif self.path == "/answer?item=7":
                    request = self.headers["X-Undo-Request"]
                    case.manifest = self.headers.get("X-Save-Pictures", "")
                    case.posts.append((request, self.headers["Content-Type"], body, self.headers["X-Action"]))
                    if len(case.posts) == 1:
                        case.first.set()
                        if case.block_first:
                            _ = case.release.wait(30)
                            return
                        if case.lose_answer:
                            case.apply(request, body)
                            return
                        if case.pending:
                            self.reply('{"outcome":"pending"}', 202)
                            return
                    else:
                        case.second.set()
                    if request in case.completed:
                        self.reply(case.confirmed_reply, outcome="confirmed")
                    elif len(case.posts) <= case.faults:
                        self.reply('{"reason":"Internal error"}', 500)
                    elif case.faults:
                        self.reply('{"reason":"Choose a value."}', 400)
                    elif len(case.posts) <= case.outages:
                        self.reply('{"code":"console_down"}', 503)
                    else:
                        if not case.undo:
                            case.apply(request, body)
                        self.reply(json.dumps({"hold": request, "seconds": 30 if case.undo else 0}), 202, "held")
                elif self.path.startswith("/console/save-picture?"):
                    query = parse_qs(urlsplit(self.path).query)
                    identity, name = query["number"][0], query["name"][0]
                    if self.headers.get("X-No-Page-Copy") == "1":
                        case.no_copy.append(name)
                    attempts = case.uploads.setdefault(name, [])
                    attempts.append((query["hold"][0], identity, body, self.headers.get("X-Picture-Too-Large", "")))
                    if case.refuse_pictures and len(case.posts) < 2:
                        self.reply('{"result":"refused"}', (403, 414, 503)[(len(attempts) - 1) % 3])
                        if name == "screen & view.png":
                            case.screen_refusals.release()
                        case.refusals.release()
                        return
                    if name == "screen & view.png" and not case.without_storage and not case.refuse_pictures:
                        if len(attempts) == 1:
                            case.hanging.set()
                            _ = case.release.wait(30)
                            return
                        if len(attempts) == 2:
                            self.reply('{"result":"retry"}', 503)
                            return
                        if len(attempts) == 3:
                            return
                        if len(attempts) == 4:
                            self.reply("<html>Not a receipt</html>")
                            return
                    self.reply(json.dumps({"result": "stored" if body else "unreadable"}))
                elif self.path.endswith("/confirm"):
                    case.confirmations.append((self.path, int(self.headers["X-Save-Pressed-Ms"]),
                                               int(self.headers["X-Save-Delay-Ms"])))
                    case.completed.add(self.path.split("/")[2])
                    if case.pending and len(case.confirmations) == 1:
                        self.reply("{}", 404)
                        return
                    if case.lose_confirm and len(case.confirmations) == 1:
                        return
                    self.reply(json.dumps({"keep_seconds": case.keep_seconds}), 404 if case.faults else 200,
                               outcome="missing" if case.faults else "")
                    case.confirmed.set()
                elif self.path.endswith("/undo"):
                    self.reply('{"outcome":"undone"}')
                else:
                    self.reply("{}")

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Fixture))
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.release.set)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        self.pages["/console"] = "<script>" + save_outbox.SCRIPT + "</script>"

    def open_sender(self, setup: str = "", *, framed: bool = False, send: str = SEND) -> None:
        self.pages["/send"] = "<textarea></textarea><script>" + setup + page_frame.HELD_SEND_SCRIPT + send + "</script>"
        self.pages["/frame"] = self.pages["/console"] + '<iframe src="/send"></iframe>'
        path = "/frame" if framed else "/send"
        _ = self.enterContext(self.browser.page(self.origin + path, 1000, 760))
        self.assertTrue(self.first.wait(10))

    def until(self, condition: str) -> None:
        deadline = time.monotonic() + 10
        script = """
const done=arguments[0],end=performance.now()+10000;
function check(){
 if(CONDITION) done(true);
 else if(performance.now()>end) done(false);
 else requestAnimationFrame(check);
}
check();
""".replace("CONDITION", condition)
        while True:
            try:
                result = self.browser.command("WebDriver:ExecuteAsyncScript", {"script": script, "args": []})
                # Firefox can still show the old page after Navigate returns. Its unload gives no value.
                if cast(dict[str, object], result)["value"] is not None or time.monotonic() > deadline:
                    break
            except RuntimeError as error:
                if "Document was unloaded" not in str(error) or time.monotonic() > deadline:
                    raise
        self.assertTrue(cast(dict[str, object], result)["value"], condition)

    def navigate(self, path: str) -> None:
        """Open the path. Return when Firefox shows the new page, because Navigate returns before that."""
        previous = cast(float, self.browser.script("return performance.timeOrigin;", []))
        _ = self.browser.command("WebDriver:Navigate", {"url": self.origin + path})
        self.until(f"performance.timeOrigin!=={previous!r}")

    def check_result(self) -> None:
        self.assertTrue(self.confirmed.wait(20))
        self.until("!localStorage.length")
        request = self.posts[0][0]
        self.assertTrue(request)
        self.assertEqual(set(self.posts), {(request, "application/x-www-form-urlencoded;charset=UTF-8",
                                            b"words=These+words+must+survive.", "answer")})
        self.assertEqual(self.confirmations[0][0], f"/send-hold/{request}/confirm")
        self.assertEqual(self.applications, {} if self.faults else {request: [b"words=These+words+must+survive."]})

    def test_new_item_renews_the_token_on_the_same_request(self) -> None:
        path = "/console/studio/new-item"
        self.pages[path] = '{"token":"fresh"}'
        self.pages["/send"] = "<body><script>" + page_frame.HELD_SEND_SCRIPT + """
void heldFetch('/console/studio/new-item',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({request_id:'draft',words:'Keep the title.',token:'old'})},null)
 .then(response=>response.json()).then(reply=>{if(reply.saved) document.title='saved';});
</script>"""
        with self.browser.page(self.origin + "/send", 1000, 760):
            self.until("document.title==='saved' && !localStorage.length")
        first, second = self.posts
        self.assertEqual(first[0], second[0])
        self.assertEqual([json.loads(post[2]) for post in self.posts],
                         [{"request_id": "draft", "words": "Keep the title.", "token": token}
                          for token in ("old", "fresh")])
        self.assertEqual([row[0] for row in self.confirmations], [f"/send-hold/{first[0]}/confirm"])

    def test_outage_beyond_both_old_limits(self) -> None:
        self.outages = 48
        self.open_sender(OUTAGE)
        self.check_result()
        self.assertGreater(self.confirmations[0][2], 600000)
        self.assertTrue(self.browser.script("""
const failures=JSON.parse(document.body.dataset.failures);
return failures.length===48 && failures.every(f=>f.failedAt===failures[0].failedAt && f.code==='console_down');
""", []))

    def test_repeated_server_faults_slow_down_and_a_refusal_ends_the_send(self) -> None:
        self.faults = 6
        self.open_sender(OUTAGE)
        self.check_result()
        self.assertEqual(len(self.posts), 7)
        self.assertGreaterEqual(self.confirmations[0][2], 48000)
        self.assertEqual(self.browser.script("return document.querySelector('textarea').value;", []),
                         "These words must survive.")

    def test_lost_answers_keep_the_request_and_delay(self) -> None:
        self.lose_answer = self.lose_confirm = True
        self.open_sender()
        self.check_result()
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.confirmations, [self.confirmations[0]] * 2)

    def test_console_reloads_without_the_sender(self) -> None:
        self.block_first = True
        self.open_sender(framed=True)
        pressed = self.browser.script("return JSON.parse(localStorage.getItem(localStorage.key(0))).pressedAt;", [])
        self.navigate("/console")
        self.check_result()
        self.assertEqual(self.confirmations[0][1], pressed)

    def test_a_refusal_waits_for_the_page_that_shows_it(self) -> None:
        self.block_first = True
        self.faults = 1
        self.open_sender(framed=True, send=SEND.replace("itemName:", "keepRefusal:true,itemName:"))
        self.navigate("/console")
        self.assertTrue(self.confirmed.wait(20))
        self.until("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
        self.assertEqual(self.browser.script("""
const take=path=>saveOutbox.takeRefusals(path).map(row=>[row.body,row.response.status]);
return [take('/console'),take('/answer?item=7'),take('/answer?item=7'),localStorage.length];
""", []), [[], [["words=These+words+must+survive.", 400]], [], 0])

    def test_an_open_page_gets_its_refusal_one_time(self) -> None:
        self.faults = 1
        self.open_sender(FAST_REFUSAL, send=SEND.replace("itemName:", "keepRefusal:true,itemName:").replace(
            "if((await response.json()).saved) field.value='';", """
 const records=Object.keys(localStorage).filter(key=>key.startsWith('console-refused:'));
 document.body.dataset.stored=JSON.stringify(records.map(key=>JSON.parse(JSON.parse(localStorage[key]).reply.body).reason));
 const reason=document.createElement('p');
 reason.textContent=(await response.json()).reason;
 document.body.append(reason);
"""))
        self.assertTrue(self.confirmed.wait(20))
        self.until("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
        self.until("document.querySelector('p') && !localStorage.length")
        self.assertEqual(self.browser.script("return JSON.parse(document.body.dataset.stored);", []), ["Choose a value."])
        self.assertEqual(self.browser.script("return [...document.querySelectorAll('p')].map(line=>line.textContent);", []),
                         ["Choose a value."])
        self.assertEqual(self.browser.script("return [saveOutbox.takeRefusals('/answer?item=7').length,localStorage.length];", []), [0, 0])

    def test_a_resumed_hold_shows_its_refusal_once(self) -> None:
        self.block_first = True
        self.faults = 1
        self.open_sender(send=SEND.replace("itemName:", "keepRefusal:true,itemName:"))
        self.pages["/resume"] = "<body><script>" + FAST_REFUSAL + page_frame.HELD_SEND_SCRIPT + """
const id=saveOutbox.lastPress().id;
function show(reason){
 const line=document.createElement('p');
 line.textContent=reason;
 document.body.append(line);
}
addEventListener('console-save-changed',()=>{
 for(const record of saveOutbox.takeRefusals('/answer?item=7')) record.response.json().then(reply=>show(reply.reason));
});
heldFetch.resume(id).then(response=>response.json()).then(reply=>show(reply.reason));
</script>"""
        self.navigate("/resume")
        self.assertTrue(self.confirmed.wait(20))
        self.until("document.querySelector('p') && !localStorage.length")
        self.assertEqual(self.browser.script("return [...document.querySelectorAll('p')].map(line=>line.textContent);", []),
                         ["Choose a value."])

        # A joined request can leave only its refusal and the ID of the hold on the next page.
        self.pages["/joined"] = "<body><script>" + FAST_REFUSAL + page_frame.HELD_SEND_SCRIPT + """
const hold='b'.repeat(24);
localStorage.setItem('console-refused:'+'a'.repeat(24),JSON.stringify({hold,path:'/answer?item=7',body:'words=Keep',
 reply:{status:400,body:JSON.stringify({reason:'Choose a value.'})}}));
function show(reply){
 const line=document.createElement('p');
 line.textContent=reply.reason;
 document.body.append(line);
}
heldFetch.resume(hold).then(response=>response.json()).then(show);
for(const row of saveOutbox.takeRefusals('/answer?item=7')) row.response.json().then(show);
</script>"""
        self.navigate("/joined")
        self.until("document.querySelector('p') && !localStorage.length")
        self.assertEqual(self.browser.script("return [...document.querySelectorAll('p')].map(line=>line.textContent);", []),
                         ["Choose a value."])

    def test_joined_hold_refusal_does_not_return_after_reload(self) -> None:
        page = "<body><script>" + page_frame.HELD_SEND_SCRIPT + """
const hold='a'.repeat(24),joined='b'.repeat(24),path='/answer?item=7',body='words=Keep';
const reason='Choose a value.',headers={'X-Send-Hold-Outcome':'result'};
const later=window.setTimeout;
window.setTimeout=(run,ms,...args)=>{
 if(ms===5000){window.expire=run;return;}
 return later(run,ms,...args);
};
const show=message=>document.body.append(Object.assign(document.createElement('p'),{textContent:message}));
const read=()=>{for(const row of saveOutbox.takeRefusals(path)) show(row.reason);};
addEventListener('console-refusal-ready',read);
const refuse=()=>Response.json({reason},{status:400,headers});
window.fetch=async url=>String(url).endsWith('/confirm') ? Response.json({}) : refuse();
if(location.pathname==='/again') read();
else {
 const save=id=>{
  const key='console-save:'+id;
  localStorage.setItem(key,JSON.stringify({key,id,hold,path,body,keepRefusal:true,stored:true,pressedAt:Date.now(),timeout:30000}));
 };
 save(hold);
 if(location.pathname==='/before'){
  localStorage.setItem('console-refused:'+joined,JSON.stringify({hold,path,body,reply:{status:400,body:JSON.stringify({reason})}}));
 }else save(joined);
 const fetchNow=window.fetch;
 let first=true;
 window.fetch=async url=>{
  if(String(url).endsWith('/confirm')) return fetchNow(url);
  if(first){first=false;return refuse();}
  return new Promise(resolve=>{window.finishJoined=()=>resolve(refuse());});
 };
 heldFetch.resume(hold).then(response=>response.json()).then(reply=>show(reply.reason));
 read();
}
</script>"""
        self.pages["/again"] = page
        for timing in ("before", "during", "after", "reload", "early"):
            path = "/" + timing
            self.pages[path] = page
            with self.subTest(timing=timing), self.browser.page(self.origin + path, 1000, 760):
                self.until("window.expire && document.querySelector('p') && !localStorage['console-save:'+'a'.repeat(24)]")
                if timing != "before":
                    self.until("window.finishJoined")
                if timing == "during":
                    _ = self.browser.script("window.finishJoined();", [])
                    self.until("!localStorage['console-save:'+'b'.repeat(24)]")
                if timing != "early":
                    _ = self.browser.script("window.expire();", [])
                if timing == "after":
                    _ = self.browser.script("window.finishJoined();", [])
                    self.until("!localStorage['console-save:'+'b'.repeat(24)]")
                self.assertEqual(self.browser.script("return document.body.innerText.trim();", []), "Choose a value.")
                self.navigate("/again")
                self.until("!Object.keys(localStorage).some(key=>key.startsWith('console-save:'))")
                self.assertEqual(self.browser.script("return [document.body.innerText.trim(),localStorage.length];", []),
                                 ["Choose a value." if timing == "early" else "", 0])

    def test_closing_the_frame_retries_the_lost_request(self) -> None:
        self.block_first = True
        for denied in (False, True):
            with self.subTest(denied=denied):
                self.first.clear()
                self.confirmed.clear()
                self.posts.clear()
                self.confirmations.clear()
                self.applications.clear()
                setup = "<script>window.failures=0;addEventListener('console-save-failed',()=>window.failures++);</script>"
                if denied:
                    setup += "<script>Storage.prototype.setItem=()=>{throw new Error('Full');};</script>"
                self.pages["/console"] = setup + "<script>" + save_outbox.SCRIPT + "</script>"
                if denied:
                    self.pages["/frame"] = self.pages["/console"] + '<iframe src="/send"></iframe>'
                    self.navigate("/frame")
                    self.assertTrue(self.first.wait(10))
                else:
                    self.open_sender("""
const send=window.fetch.bind(window);
window.fetch=(url,options)=>{top.firstSend ??= options;return send(url,options);};
""", framed=True)
                self.assertEqual(self.browser.script("return localStorage.length;", []), 0 if denied else 1)
                _ = self.browser.script("document.querySelector('iframe').remove();", [])
                self.assertEqual(self.browser.script("return [firstSend.keepalive,firstSend.signal.aborted];", []),
                                 [True, False], "The browser can complete the first request.")
                self.check_result()
                self.assertEqual(self.browser.script("return window.failures;", []), 0)

    def test_closing_the_frame_continues_the_result_read(self) -> None:
        self.block_result = True
        self.open_sender(framed=True)
        self.assertTrue(self.reading.wait(10))
        _ = self.browser.script("document.querySelector('iframe').remove();", [])
        self.check_result()
        self.assertEqual((len(self.posts), self.reads), (1, 2))

    def test_closing_the_frame_keeps_the_reason_of_a_failed_save(self) -> None:
        self.failed_reads = 1000
        self.open_sender(framed=True, send=SEND.replace("itemName:", "onPending:()=>new Promise(()=>{}),itemName:"))
        failed = "saveOutbox.unanswered()[0]?.unsavedReason==='save_failed'"
        self.until(failed)
        _ = self.browser.script("document.querySelector('iframe').remove();", [])
        reads, deadline = self.reads, time.monotonic() + 10
        # The outbox handles one reply before it starts the next read.
        while self.reads < reads + 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertGreaterEqual(self.reads, reads + 2)
        self.assertTrue(self.browser.script(f"return {failed};", []))
        self.failed_reads = 0
        self.check_result()

    def test_two_tabs_send_the_same_request(self) -> None:
        self.block_first = True
        self.open_sender()
        first = cast(dict[str, str], self.browser.command("WebDriver:GetWindowHandle"))["value"]
        second = cast(dict[str, str], self.browser.command("WebDriver:NewWindow", {"type": "tab"}))["handle"]
        try:
            _ = self.browser.command("WebDriver:SwitchToWindow", {"handle": second})
            self.navigate("/console")
            self.assertTrue(self.second.wait(10))
            self.check_result()
            self.release.set()
        finally:
            _ = self.browser.command("WebDriver:CloseWindow")
            _ = self.browser.command("WebDriver:SwitchToWindow", {"handle": first})

        self.until("!document.querySelector('textarea').value")
        self.assertEqual(len(self.applications), 1)
        self.assertEqual(len(self.confirmations), 1)

    def late_result_error(self, *, lost: bool) -> list[dict[str, object]]:
        """Let the first tab change the save state while the second tab reads the result."""
        self.applied_reads = 1
        self.open_sender("""
const send=window.fetch.bind(window);
let reads=0;
window.fetch=async (url,options)=>{
 if(!reads && options.method==='POST') return send(url,options);
 if(LOST && !reads++) return send(url,options);
 if(!window.blocked){
  window.blocked=true;
  await new Promise(resolve=>addEventListener('storage',event=>{
   if(event.key==='reading') resolve();
  }));
  if(!LOST) return send(url,options);
  return Response.json({keep_seconds:3600},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}});
 }
 if(options.method==='POST') return Response.json({},{status:503,headers:{'X-Save-Fault':'disk_full'}});
 return new Promise(()=>{});
};
""".replace("LOST", json.dumps(lost)))
        self.until("window.blocked")
        self.pages["/late"] = """<script>
window.states=[];
const store=Storage.prototype.setItem;
Storage.prototype.setItem=function(key,value){
 store.call(this,key,value);
 if(key.startsWith('console-save:')) states.push(JSON.parse(value));
};
window.fetch=()=>new Promise(resolve=>{
 addEventListener('storage',event=>{
  const entry=JSON.parse(event.newValue);
  if(LOST ? entry.fault==='disk_full' : entry.reached) resolve(Response.json({},{status:503}));
 });
 localStorage.setItem('reading','true');
});
addEventListener('console-save-failed',()=>window.failed=true);
</script>""".replace("LOST", json.dumps(lost)) + self.pages["/console"]
        first = cast(dict[str, str], self.browser.command("WebDriver:GetWindowHandle"))["value"]
        second = cast(dict[str, str], self.browser.command("WebDriver:NewWindow", {"type": "tab"}))["handle"]
        try:
            _ = self.browser.command("WebDriver:SwitchToWindow", {"handle": second})
            self.navigate("/late")
            self.until("window.failed")
            return cast(list[dict[str, object]], self.browser.script("return states;", []))
        finally:
            _ = self.browser.command("WebDriver:CloseWindow")
            _ = self.browser.command("WebDriver:SwitchToWindow", {"handle": first})

    def test_a_late_error_keeps_the_save_from_another_tab(self) -> None:
        states = self.late_result_error(lost=False)
        self.assertTrue(states)
        for entry in states:
            self.assertNotIn("unsavedReason", entry)
            self.assertNotIn("fault", entry)
            self.assertTrue(entry["reached"])

    def test_a_late_error_keeps_the_loss_from_another_tab(self) -> None:
        entry = self.late_result_error(lost=True)[-1]
        self.assertNotIn("reached", entry)
        self.assertTrue(entry["unsavedReason"])
        self.assertNotIn("hold", entry)

    def test_a_visible_window_continues_when_the_sending_window_closes(self) -> None:
        self.pages["/idle"] = self.pages["/console"]
        with self.browser.page(self.origin + "/idle", 1000, 760):
            idle = cast(dict[str, str], self.browser.command("WebDriver:GetWindowHandle"))["value"]
            sending = cast(dict[str, str], self.browser.command("WebDriver:NewWindow", {"type": "window"}))["handle"]
            _ = self.browser.command("WebDriver:SwitchToWindow", {"handle": sending})
            self.block_first = True
            self.pages["/send"] = "<textarea></textarea><script>" + page_frame.HELD_SEND_SCRIPT + SEND + "</script>"
            self.navigate("/send")
            self.assertTrue(self.first.wait(10))
            _ = self.browser.command("WebDriver:SwitchToWindow", {"handle": idle})
            self.assertFalse(self.browser.script("return document.hidden || saveOutbox.active.size>0;", []))
            _ = self.browser.command("WebDriver:SwitchToWindow", {"handle": sending})
            _ = self.browser.command("WebDriver:CloseWindow")
            _ = self.browser.command("WebDriver:SwitchToWindow", {"handle": idle})
            self.assertTrue(self.second.wait(10))
            self.check_result()

    def test_undo_keeps_the_words_in_the_field(self) -> None:
        self.undo = True
        self.open_sender()
        self.until("document.querySelector('[data-send-undo] button')")
        _ = self.browser.script("document.querySelector('[data-send-undo] button').click();", [])
        self.until("document.title==='undone' && !localStorage.length")
        self.assertEqual(self.browser.script("return document.querySelector('textarea').value;", []),
                         "These words must survive.")
        self.assertEqual(self.confirmations, [])
        self.assertEqual(self.applications, {})
        self.assertFalse(self.browser.script("return document.sendActive();", []))

    def open_picture_sender(self, setup: str = "") -> None:
        self.open_sender(setup + """
const pictures=[new File(['image'],'screen & view.png',{type:'image/png'}),
 new File(['bad'],'unreadable.png',{type:'image/png'}),new File(['too large'],'large.png',{type:'image/png'})];
const read=File.prototype.arrayBuffer;
File.prototype.arrayBuffer=function(){
 if(this.name==='unreadable.png') throw new DOMException('Cannot read');
 return read.call(this);
};
""", send="""
const id=heldFetch.newId();
saveOutbox.stage(id,saveOutbox.describe(pictures,5),pictures);
""" + SEND.replace("method:'POST'", "holdRequestId:id,method:'POST'"))

    def check_pictures(self, attempts: int, *, word_posts: int = 1) -> None:
        try:
            self.until("window.saveOutbox && !saveOutbox.active.size")
        except AssertionError as error:
            pending = self.browser.script("return Array.from(saveOutbox.active.values(),entry=>entry.pictures);", [])
            self.fail(f"{error}. Pending {pending}. Uploads {self.uploads}")
        self.check_result()
        self.assertEqual(len(self.posts), word_posts)
        self.assertEqual(self.manifest, "3")
        names = ["screen & view.png", "unreadable.png", "large.png"]
        self.assertCountEqual(self.uploads, names)
        for number, (name, data, large, count) in enumerate(zip(
                names, (b"image", b"", b""), ("", "", "1"), (attempts, 1, 1), strict=True), 1):
            self.assertEqual(self.uploads[name], [(self.posts[0][0], str(number), data, large)] * count)

    def test_pictures_resume_after_the_words_and_survive_a_lost_reply(self) -> None:
        # Advance the retry clock for the three failures after reload.
        self.pages["/console"] = "<script>" + OUTAGE + "</script>" + self.pages["/console"]
        self.open_picture_sender()
        self.assertTrue(self.hanging.wait(10))
        self.assertTrue(self.confirmed.is_set())
        self.until("!document.querySelector('textarea').value && saveOutbox.active.size===1")
        self.until("JSON.parse(localStorage.getItem(localStorage.key(0))).pictures.length===1")
        self.navigate("/console")
        self.check_pictures(5)

    def test_unavailable_storage_keeps_the_field_until_confirmation(self) -> None:
        self.block_first = True
        self.without_storage = True
        self.open_picture_sender("indexedDB.open=()=>{throw new Error();};Storage.prototype.setItem=()=>{throw new DOMException('Full','QuotaExceededError');};")
        self.assertEqual(self.browser.script("return document.querySelector('textarea').value;", []),
                         "These words must survive.")
        self.release.set()
        self.check_pictures(1, word_posts=2)
        self.until("!document.querySelector('textarea').value")

    def test_pending_and_unmarked_replies_keep_one_entry(self) -> None:
        self.pending = True
        self.open_sender(send=SEND + """
const again=heldFetch('/answer?item=7',{method:'POST',body:new URLSearchParams({words:field.value}),
 headers:{'X-Action':'answer'},itemName:'L7',buttonName:'Answer'},null);
again.then(response=>response.json()).then(reply=>{if(reply.saved) document.title='joined';});
""")
        self.until("document.title==='joined' && !document.querySelector('textarea').value")
        self.check_result()
        self.assertEqual((len(self.posts), self.reads, len(self.confirmations)), (2, 3, 2))

    def test_result_reads_wait_longer_while_the_delivery_waits(self) -> None:
        self.pending_reads = 4
        self.open_sender("""
const send=window.fetch.bind(window);
window.resultReads=[];
window.fetch=(url,options)=>{
 if(String(url).startsWith('/send-hold/') && !options.method) resultReads.push(performance.now());
 return send(url,options);
};
""")
        self.check_result()
        gaps = cast(list[float], self.browser.script("return resultReads.slice(1).map((at,index)=>at-resultReads[index]);", []))
        self.assertEqual(len(gaps), 4)
        for gap, least in zip(gaps, (250, 500, 1000, 1000), strict=True):
            self.assertGreaterEqual(gap, least - 5, gaps)

    def test_the_entry_says_why_its_words_are_not_saved(self) -> None:
        self.outages, self.failed_reads, self.pending_reads = 1, 2, 3
        self.open_sender("""
window.unsaved=[];
addEventListener('console-save-changed',()=>{
 const entry=localStorage.length ? JSON.parse(localStorage.getItem(localStorage.key(0))) : {};
 const reason=[entry.unsavedReason,entry.fault].filter(Boolean).join(' ');
 if(unsaved.at(-1)!==reason) unsaved.push(reason);
});
""")
        self.check_result()
        self.assertEqual(self.browser.script("return unsaved;", []), ["", "server_error other", "", "save_failed disk_full", ""])

    def check_reasons_after_the_save(self, expected: list[str], *, lost: bool) -> None:
        """Only a delivery waits, and then the connection ends three times. Read each reason that the entry gives."""
        self.applied_reads = 1
        self.open_sender("""
window.unsaved=[];
addEventListener('console-save-changed',()=>{
 const entry=localStorage.length ? JSON.parse(localStorage.getItem(localStorage.key(0))) : {};
 const reason=[entry.unsavedReason,entry.fault].filter(Boolean).join(' ');
 if(unsaved.at(-1)!==reason) unsaved.push(reason);
});
const send=window.fetch.bind(window);
window.lostRequests=0;
let reads=0;
window.fetch=(url,options={})=>{
 const readsResult=String(url).startsWith('/send-hold/') && options.method!=='POST';
 if(readsResult) reads++;
 if(LOST && readsResult && reads===2)
  return Promise.resolve(Response.json({keep_seconds:3600},{status:404,headers:{'X-Send-Hold-Outcome':'missing'}}));
 if(reads>1 && lostRequests<3){lostRequests++;return Promise.reject(new TypeError('The server restarts.'));}
 return send(url,options);
};
""".replace("LOST", json.dumps(lost)))
        self.check_result()
        self.assertEqual(self.browser.script("return [unsaved,lostRequests];", []), [expected, 3])

    def test_a_restart_while_only_the_delivery_waits_gives_no_reason(self) -> None:
        self.check_reasons_after_the_save([""], lost=False)

    def test_a_press_that_the_server_lost_gives_its_reason_again(self) -> None:
        self.check_reasons_after_the_save(["", "no_answer no_answer", ""], lost=True)

    def test_one_storage_read_error_keeps_the_proof_of_a_save(self) -> None:
        self.applied_reads = 1
        self.open_sender("""
const send=window.fetch.bind(window),read=Storage.prototype.getItem;
let missed=false;
addEventListener('console-save-failed',()=>window.failed=true);
window.fetch=async (url,options)=>{
 if(missed) return Response.json({},{status:503});
 const response=await send(url,options);
 if(response.headers.get('X-Send-Hold')==='pending'){
  Storage.prototype.getItem=function(){
   Storage.prototype.getItem=read;
   missed=true;
   throw new Error('Unavailable');
  };
 }
 return response;
};
""")
        self.until("window.failed")
        entry = cast(dict[str, object], self.browser.script("return saveOutbox.unanswered()[0];", []))
        self.assertNotIn("unsavedReason", entry)
        self.assertTrue(entry["reached"])

    def test_on_pending_reports_the_proof_of_a_save_once(self) -> None:
        self.failed_reads = 1
        self.open_sender("""
function onPending(){
 window.before=saveOutbox.unanswered()[0].unsavedReason;
 window.changes=[];
 addEventListener('console-save-changed',()=>{
  const entry=saveOutbox.unanswered()[0];
  changes.push([entry.reached,entry.unsavedReason,entry.fault]);
 });
 window.fetch=()=>new Promise(()=>{window.nextRead=true;});
 return true;
}
""", send=SEND.replace("itemName:", "onPending,itemName:"))
        self.until("window.nextRead")
        self.assertEqual(self.browser.script("return [before,changes];", []), ["save_failed", [[True, None, None]]])

    def test_a_full_browser_store_keeps_the_proof_of_a_save(self) -> None:
        self.applied_reads = 1
        self.open_sender("""
const store=Storage.prototype.setItem,send=window.fetch.bind(window);
let full=false;
Storage.prototype.setItem=function(key,value){
 if(value.includes('"reached":true')){
  full=true;
  throw new DOMException('Full','QuotaExceededError');
 }
 return store.call(this,key,value);
};
window.fetch=(...args)=>full ? Promise.resolve(Response.json({},{status:503})) : send(...args);
""")
        self.until("saveOutbox.unanswered()[0]?.failedAt")
        entry = cast(dict[str, object], self.browser.script("return saveOutbox.unanswered()[0];", []))
        self.assertNotIn("unsavedReason", entry)
        self.assertTrue(entry["reached"])

    def test_a_full_browser_store_does_not_hide_the_reason(self) -> None:
        self.failed_reads = 1000
        self.open_sender("""
const store=Storage.prototype.setItem;
Storage.prototype.setItem=function(key,value){
 if(value.includes('unsavedReason')) throw new DOMException('Full','QuotaExceededError');
 return store.call(this,key,value);
};
""")
        self.until("saveOutbox.unanswered()[0]?.unsavedReason==='save_failed'")
        self.assertFalse(self.browser.script("return Object.values(localStorage).some(value=>value.includes('unsavedReason'));", []))
        self.failed_reads = 0
        self.check_result()

    def test_a_device_without_a_network_is_the_reason(self) -> None:
        self.open_sender("""
Object.defineProperty(navigator,'onLine',{get:()=>false});
const send=window.fetch.bind(window);
let lost=0;
window.reasons=[];
window.fetch=(...request)=>++lost<4 ? Promise.reject(new TypeError('No network.')) : send(...request);
addEventListener('console-save-changed',()=>{const reason=saveOutbox.unanswered()[0]?.fault;if(reason) reasons.push(reason);});
""")
        self.check_result()
        self.assertEqual(self.browser.script("return [...new Set(reasons)];", []), ["no_network"])

    def test_an_older_save_names_the_reason_of_a_newer_save(self) -> None:
        """An older save without a reply can wait for its time limit, or it can lose its connection. The server runs."""
        for error, reason in (("new DOMException('Late','TimeoutError')", "server_error older_save"),
                              ("new TypeError('The connection ended.')", "no_answer no_answer")):
            with self.subTest(reason=reason):
                self.pages["/send"] = "<script>" + page_frame.HELD_SEND_SCRIPT + """
const older={key:'console-save:older',id:'older',path:'/older',headers:[],body:'words=Old',stored:true,timeout:3000,
 order:0,group:'item',failedAt:1,pressedAt:1};
localStorage.setItem(older.key,JSON.stringify(older));
window.fetch=url=>url==='/console/health' ? Promise.resolve(new Response('')) : Promise.reject(OLDER_FAILURE);
void heldFetch('/answer?item=7',{method:'POST',body:new URLSearchParams({words:'New'}),group:'item',itemName:'L7',buttonName:'Answer',
 onRequestId:id=>{window.newerId=id;}},null);
window.newer=()=>saveOutbox.unanswered().find(entry=>entry.id===newerId);
</script>""".replace("OLDER_FAILURE", error)
                with self.browser.page(self.origin + "/send", 1000, 760):
                    try:
                        self.until("window.newer?.()?.unsavedReason")
                        self.assertEqual(self.browser.script("return newer().unsavedReason+' '+newer().fault;", []), reason)
                    finally:
                        _ = self.browser.script("localStorage.clear();", [])

    def test_a_reload_during_a_request_does_not_mark_the_entry(self) -> None:
        self.block_result = True
        self.open_sender("""
const store=Storage.prototype.setItem;
Storage.prototype.setItem=function(key,value){
 if(this===localStorage && JSON.parse(value).unsavedReason) store.call(sessionStorage,'marked',value);
 return store.call(this,key,value);
};
""")
        self.assertTrue(self.reading.wait(10))
        self.navigate("/console")
        self.check_result()
        self.assertIsNone(self.browser.script("return sessionStorage.getItem('marked');", []))

    def wait_for_screen_refusals(self, count: int) -> None:
        for _ in range(count):
            self.assertTrue(self.screen_refusals.acquire(timeout=10), self.uploads)

    def test_a_refused_picture_stays_while_a_later_save_goes_out(self) -> None:
        self.refuse_pictures = True
        self.open_picture_sender()
        self.until("!document.querySelector('textarea').value && saveOutbox.active.size===1")
        self.wait_for_screen_refusals(1)
        _ = self.browser.script("""
void heldFetch('/answer?item=7',{method:'POST',body:new URLSearchParams({words:'Later words.'}),
 headers:{'X-Action':'answer'},itemName:'L7',buttonName:'Answer'},null);
""", [])
        self.assertTrue(self.second.wait(10))
        self.until("!saveOutbox.active.size && !localStorage.length")
        self.assertEqual(list(self.applications.values()), [[b"words=These+words+must+survive."], [b"words=Later+words."]])
        sent = self.uploads["screen & view.png"]
        self.assertGreater(len(sent), 1)
        self.assertEqual(set(sent), {(self.posts[0][0], "1", b"image", "")})

    def test_a_picture_that_the_server_always_refuses_stays_until_it_is_stored(self) -> None:
        self.refuse_pictures = True
        # Shorten each wait between two tries. The time limit is not near.
        self.open_picture_sender("""
const later=window.setTimeout;
window.setTimeout=(callback,ms,...args)=>later(callback,Math.min(ms,20),...args);
window.failures=0;
addEventListener('console-save-failed',()=>failures++);
""")
        self.wait_for_screen_refusals(10)
        sent = self.uploads["screen & view.png"]
        kept = "saveOutbox.active.size===1 && JSON.parse(localStorage.getItem(localStorage.key(0))).pictures.length===3"
        self.until("!document.querySelector('textarea').value && " + kept)
        self.assertEqual(self.browser.script("return failures;", []), 0)
        self.navigate("/console")
        self.until("!document.querySelector('textarea') && window.saveOutbox && " + kept)
        self.refuse_pictures = False
        self.until("!saveOutbox.active.size && !localStorage.length")
        self.assertEqual(set(sent), {(self.posts[0][0], "1", b"image", "")})
        self.check_result()
        self.assertEqual(len(self.posts), 1)

    def check_kept_picture(self) -> None:
        """Wait until the browser database has the file of the first picture."""
        _ = self.browser.script("""
const script=document.createElement('script');
script.textContent=`{
 const row=JSON.parse(localStorage.getItem(localStorage.key(0))).pictures[0];
 const look=async()=>{
  // A failed read must not stop the check.
  const saved=await saveOutbox.draftTransaction('readonly',store=>store.get(row.id)).catch(()=>null);
  if(saved?.file) document.title='kept';
  else requestAnimationFrame(look);
 };
 void look();
}`;
document.documentElement.append(script);
""", [])
        self.until("document.title==='kept'")

    def seed_entry(self, *rows: dict[str, object], file: str = "", age: int = 0, **fields: object) -> str:
        """Store a confirmed press from an earlier page, with its picture rows. Return its hold ID."""
        hold = "c" * 24
        pictures = [{"id": f"picture-{number}", "number": number, "type": "image/png", "tooLarge": False, **row}
                    for number, row in enumerate(rows, 1)]
        entry = {"key": "console-save:" + hold, "id": hold, "hold": hold, "path": "/answer?item=7", "body": "words=Keep",
                 "headers": [], "stored": True, "timeout": 3000, "order": 0, "delay": 0, "confirmed": True,
                 "pictures": pictures, **fields}
        # A field with the value None is absent from the stored press.
        entry = {name: value for name, value in entry.items() if value is not None}
        self.pages["/seed"] = "<script>" + save_outbox.SCRIPT + """</script><script>
addEventListener('pageshow',()=>setTimeout(async()=>{
 const entry=ENTRY,file=FILE;
 if(file) for(const row of entry.pictures)
  await saveOutbox.draftTransaction('readwrite',store=>store.put({file:new Blob([file])},row.id));
 localStorage.setItem(entry.key,JSON.stringify({...entry,pressedAt:Date.now()-AGE}));
 document.title='seeded';
},0));
</script>""".replace("ENTRY", json.dumps(entry)).replace("FILE", json.dumps(file)).replace("AGE", str(age))
        _ = self.enterContext(self.browser.page(self.origin + "/seed", 1000, 760))
        self.until("document.title==='seeded'")
        return hold

    def test_an_entry_of_an_older_page_gets_the_limit_and_sends_its_picture(self) -> None:
        self.refuse_pictures = True
        hold = self.seed_entry({"name": "old.png"}, file="image")
        self.navigate("/console")
        self.assertTrue(self.refusals.acquire(timeout=10))
        self.assertEqual(self.browser.script("""
const entry=JSON.parse(localStorage.getItem(localStorage.key(0)));
return [entry.keepSeconds,saveOutbox.active.size,Boolean(saveOutbox.lastPress())];
""", []), [self.keep_seconds, 1, False])
        self.refuse_pictures = False
        self.until("!saveOutbox.active.size && !localStorage.length")
        self.assertEqual([row[0] for row in self.confirmations], [f"/send-hold/{hold}/confirm"])
        self.assertEqual(set(self.uploads["old.png"]), {(hold, "1", b"image", "")})
        self.assertEqual(self.posts, [])

    def test_a_confirmed_press_stops_waiting_before_its_picture_arrives(self) -> None:
        self.refuse_pictures = True
        hold = self.seed_entry({"name": "late.png"}, file="image", confirmed=None, delay=None)
        # Another page confirmed this press. The server gives no facts of its reply.
        self.completed.add(hold)
        self.confirmed_reply = '{"hold_state":"confirmed"}'
        self.pages["/console"] += """<script>
addEventListener('console-save-changed',()=>{window.waitingPresses=saveOutbox.waiting().filter(entry=>!entry.confirmed).length;});
</script>"""
        self.navigate("/console")
        self.assertTrue(self.refusals.acquire(timeout=10))
        # A page that reads the presses only at this event must not count the press.
        self.assertEqual(self.browser.script("return [window.waitingPresses,localStorage.length];", []), [0, 1])
        self.refuse_pictures = False
        self.until("!saveOutbox.active.size && !localStorage.length")

    def test_a_picture_without_a_file_goes_out_empty_once(self) -> None:
        capture = {"path": "/console/review/new-item", "page": "review", "key": "copy"}
        hold = self.seed_entry({"name": "absent.png"}, {"name": "copy.png", "capture": capture},
                               age=31000, keepSeconds=self.keep_seconds)
        self.navigate("/console")
        self.until("window.saveOutbox && !saveOutbox.active.size && !localStorage.length")
        self.assertEqual(self.uploads, {"absent.png": [(hold, "1", b"", "")], "copy.png": [(hold, "2", b"", "")]})
        self.assertEqual(self.page_copies, [])
        self.assertEqual(self.no_copy, ["copy.png"])

    def test_the_tries_for_a_page_image_stop_after_the_limit(self) -> None:
        self.refuse_pictures = True
        capture = {"path": "/console/review/new-item", "page": "review", "key": "copy"}
        _ = self.seed_entry({"name": "copy.png", "capture": capture}, file="{}", keepSeconds=120)
        self.pages["/console"] = "<script>" + OUTAGE + MARK_END + "</script>" + self.pages["/console"]
        self.navigate("/console")
        self.until("document.body?.dataset.ended")
        copies = len(self.page_copies)
        self.assertGreater(copies, 3)
        _ = self.browser.script("document.body.dataset.end=performance.now()+300;", [])
        self.until("performance.now()>Number(document.body.dataset.end)")
        self.assertEqual(len(self.page_copies), copies)
        self.assertEqual(self.uploads, {})
        self.check_kept_picture()

    def test_the_tries_stop_after_the_limit_and_the_picture_stays(self) -> None:
        self.refuse_pictures = True
        self.keep_seconds = 120
        self.open_picture_sender(OUTAGE + MARK_END)
        kept = "saveOutbox.active.size===1 && JSON.parse(localStorage.getItem(localStorage.key(0))).pictures.length===3"
        self.until(f"!document.querySelector('textarea').value && {kept} && document.body.dataset.ended")
        self.check_kept_picture()
        sent = self.uploads["screen & view.png"]
        tries = len(sent)
        # The tries go on after 403, 414 and 503.
        self.assertGreater(tries, 3)
        self.assertEqual(set(sent), {(self.posts[0][0], "1", b"image", "")})
        # A page that loads after the limit starts no try.
        self.pages["/console"] = "<script>const now=Date.now;Date.now=()=>now()+121000;</script>" + self.pages["/console"]
        self.refuse_pictures = False
        self.navigate("/console")
        self.until(f"!document.querySelector('textarea') && window.saveOutbox && {kept} && performance.now()>500")
        self.check_kept_picture()
        self.assertEqual(len(sent), tries)
        self.assertEqual(len(self.posts), 1)

    def test_a_refused_press_keeps_its_picture_after_a_reload(self) -> None:
        self.block_first = True
        self.faults = 1
        self.open_picture_sender()
        self.check_kept_picture()
        kept = """!document.querySelector('textarea') && window.saveOutbox && (()=>{
 const entry=JSON.parse(localStorage.getItem(localStorage.key(0)));
 return entry?.refused && entry.pictures.length===3;
})()"""
        for _ in range(2):
            self.navigate("/console")
            self.until(kept + " && performance.now()>500")
            self.check_kept_picture()
            # The second page load sends no request.
            self.assertEqual((len(self.posts), len(self.confirmations)), (2, 1))
        self.assertEqual(self.uploads, {})

    def test_a_refused_press_in_its_open_page_leaves_no_entry(self) -> None:
        self.faults = 1
        self.open_picture_sender()
        self.check_result()
        self.assertEqual(self.uploads, {})

    def test_second_choice_survives_reload(self) -> None:
        self.block_first = True
        self.open_sender(send=latest_save.SCRIPT + """
const choose=pageLatestSave({saved:'Blue',show:value=>document.title=value,failed:()=>{},
 send:async value=>{
  const reply=await heldFetch.setting('/answer?item=7',{slot:'theme',replace:true,
   headers:{'X-Action':'theme'},body:new URLSearchParams({words:value}),buttonName:'Choose',itemName:'Theme'});
  return reply.ok ? value : 'failed';
 }});
choose('Dark');choose('Blue');choose('Light');
""")
        self.assertEqual(self.browser.script("return [document.title,localStorage.length];", []), ["Light", 2])
        self.navigate("/console")
        self.until("!localStorage.length")
        self.assertEqual(list(self.applications.values()), [[b"words=Dark"], [b"words=Light"]])

    def test_a_send_before_the_page_copy_is_ready_keeps_its_picture(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_workflow_fixture(folder)
        _ = write_config_fixture(folder / "review_links.conf")
        with patch.dict(os.environ, CONF_DIR=str(folder)):
            dialog = new_item_dialog.render()
        self.pages["/new"] = """<body><main><h1>Review</h1><div data-page-owner="review"><button data-owner-new>New item</button></div></main>
<script>
const stream=Blob.prototype.stream,gate=new Promise(done=>{window.finishCopy=done;});
Blob.prototype.stream=function(){
 return stream.call(this).pipeThrough(new TransformStream({async transform(chunk,controller){
  if(await gate) throw new Error("The copy failed.");
  controller.enqueue(chunk);
 }}));
};
</script>""" + dialog
        self.pages["/frame"] = "<script>" + OUTAGE + "</script>" + self.pages["/console"] + '<iframe src="/new" width="900" height="700"></iframe>'
        self.release.set()
        for outcome in ("ready", "closed", "copy failed", "image failed"):
            finished = outcome in ("ready", "image failed")
            self.fail_image = outcome == "image failed"
            self.no_copy.clear()
            self.copy_sent.clear()
            with self.subTest(outcome=outcome), self.browser.page(self.origin + "/frame", 1000, 760):
                self.first.clear()
                self.confirmed.clear()
                self.uploads.clear()
                self.until("document.querySelector('iframe')?.contentDocument?.readyState==='complete' && "
                           + "document.querySelector('iframe').contentDocument.querySelector('[data-owner-new]')")
                _ = self.browser.script("document.querySelector('iframe').contentDocument.querySelector('[data-owner-new]').click();", [])
                self.until("document.querySelector('iframe').contentDocument.querySelector('dialog[open] [data-recipients] input:checked')")
                _ = self.browser.script("""
const dialog=document.querySelector('iframe').contentDocument.querySelector('dialog[open]'),field=dialog.querySelector('textarea');
field.value='Move the gate.';
field.dispatchEvent(new Event('input',{bubbles:true}));
dialog.querySelector('[type=submit]').click();
""", [])
                self.assertTrue(self.confirmed.wait(20))
                self.assertEqual(self.uploads, {})
                copies = len(self.page_copies)
                reads = self.image_reads
                if finished:
                    _ = self.browser.script("document.querySelector('iframe').contentWindow.finishCopy();", [])
                    self.assertTrue(self.copy_sent.wait(20))
                elif outcome == "copy failed":
                    _ = self.browser.script("document.querySelector('iframe').contentWindow.finishCopy(true);", [])
                    self.until("!saveOutbox.active.size")
                _ = self.browser.script("document.querySelector('iframe').remove();", [])
                self.until("!saveOutbox.active.size && !localStorage.length")
                (hold, number, picture, _), = self.uploads["Screenshot.png"]
                self.assertEqual((hold, number, picture), (self.posts[-1][0], "1", b"snapshot" if outcome == "ready" else b""))
                with self.subTest(check="copy marker"):
                    self.assertEqual(self.no_copy, [] if finished else ["Screenshot.png"])
                with self.subTest(check="draft key"):
                    self.assertTrue(new_item_dialog.capture_key_matches_draft(
                        self.capture_key, cast(dict[str, str], json.loads(self.posts[-1][2]))["request_id"]))
                    if finished:
                        self.assertEqual(self.page_copies[-1]["capture_key"], self.capture_key)
                if self.fail_image:
                    self.assertEqual(self.image_reads - reads, 2)
                elif finished:
                    # The server was busy one time, and its first image failed.
                    self.assertEqual((len(self.page_copies), self.image_reads), (3, 3))
                    self.assertEqual({copy["token"] for copy in self.page_copies}, {"fresh"})
                    self.assertEqual(len({str(copy["capture_key"]) for copy in self.page_copies}), 1)
                else:
                    self.assertEqual(len(self.page_copies), copies)

    def test_new_item_keeps_words_without_storage(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_workflow_fixture(folder)
        _ = write_config_fixture(folder / "review_links.conf")
        with patch.dict(os.environ, CONF_DIR=str(folder)):
            dialog = new_item_dialog.render()
        self.pages["/new"] = """<body><main><div data-page-owner="review"><button data-owner-new>New item</button></div></main>
<script>
Storage.prototype.setItem=Storage.prototype.getItem=()=>{throw new DOMException('Denied','SecurityError');};
indexedDB.open=()=>{throw new DOMException('Denied','SecurityError');};
</script>""" + dialog
        with self.browser.page(self.origin + "/new", 1000, 760):
            self.until("document.readyState==='complete' && document.querySelector('[data-owner-new]')")
            _ = self.browser.script("document.querySelector('[data-owner-new]').click();", [])
            self.until("document.querySelector('dialog[open] [data-recipients] input:checked')")
            _ = self.browser.script("""
const dialog=document.querySelector('dialog[open]'), field=dialog.querySelector('textarea');
dialog.querySelector('[name=kind][value=question]').click();
field.value='Keep the whole question.';
field.dispatchEvent(new Event('input',{bubbles:true}));
dialog.querySelector('[type=submit]').click();
""", [])
            self.assertTrue(self.first.wait(10))
            self.assertEqual(self.browser.script("return document.querySelector('dialog[open] textarea').value;", []),
                             "Keep the whole question.")
            self.release.set()
            self.until("!document.querySelector('dialog[open]')")
            self.assertEqual(len(self.applications), 1)
            self.assertEqual(json.loads(self.posts[0][2])["words"], "Keep the whole question.")

    def test_resume_uses_the_press_and_skips_expired_holds(self) -> None:
        self.pages["/resume"] = "<body><script>" + FAST_REFUSAL + page_frame.HELD_SEND_SCRIPT + """
const original=Date.now()-120000;
const fields={path:'/answer?item=7',body:'words=Keep',stored:true,timeout:3000};
async function resume(id,pressedAt){
 const key='console-save:'+id;
 localStorage.setItem(key,JSON.stringify({...fields,key,id,hold:id,pressedAt,
  headers:[['X-Undo-Request',id],['X-Action','answer'],['Content-Type','application/x-www-form-urlencoded']]}));
 return (await heldFetch.resume(id)).json();
}
(async()=>{
 const old=await resume('a'.repeat(24),1);
 const recent=await resume('b'.repeat(24),original);
 document.body.dataset.result=JSON.stringify([old.reason,recent.saved,original]);
})();
</script>"""
        with self.browser.page(self.origin + "/resume", 1000, 760):
            self.until("document.body?.dataset.result && !localStorage.length")
            self.assertEqual(self.applications, {"b" * 24: [b"words=Keep"]})
            self.assertEqual(self.browser.script("return JSON.parse(document.body.dataset.result);", []),
                             [save_outbox.UNCONFIRMED_SAVE, True, self.confirmations[0][1]])
            self.assertGreaterEqual(self.confirmations[0][2], 120000)

    def test_a_confirmed_press_is_saved_only_with_the_facts_of_its_reply(self) -> None:
        page = "<body><script>" + page_frame.HELD_SEND_SCRIPT + """
(async()=>{
 const id='c'.repeat(24),key='console-save:'+id;
 localStorage.setItem(key,JSON.stringify({key,id,hold:id,path:'/answer?item=7',body:'words=Keep',headers:[],
  stored:true,timeout:3000,pressedAt:Date.now(),keepRefusal:true}));
 const response=await heldFetch.resume(id);
 // The page that waited for the reply shows it. The browser keeps the words until then.
 const refused=JSON.parse(localStorage.getItem('console-refused:'+id));
 saveOutbox.refusalShown(id);
 document.body.dataset.result=JSON.stringify([response.status,await response.json(),
  refused ? [[refused.body,refused.reply.status]] : []]);
})();
</script>"""
        self.completed.add("c" * 24)
        # This store has space for one record of the press only.
        full = """<script>
const store=Storage.prototype.setItem;
Storage.prototype.setItem=function(key,value){
 if(key.startsWith('console-refused:') && localStorage.length) throw new Error('Full');
 store.call(this,key,value);
};
</script>"""
        unproved: list[object] = [503, {"reason": save_outbox.UNCONFIRMED_SAVE}, [["words=Keep", 503]]]
        cases: tuple[tuple[str, str, list[object]], ...] = (
            ("", self.confirmed_reply, [200, {"saved": True}, []]),
            ("", '{"hold_state":"confirmed"}', unproved),
            (full, '{"hold_state":"confirmed"}', unproved))
        for setup, confirmed, expected in cases:
            self.confirmed_reply = confirmed
            self.pages["/resume"] = setup + page
            with self.subTest(setup=setup, confirmed=confirmed), self.browser.page(self.origin + "/resume", 1000, 760):
                self.until("document.body?.dataset.result && !localStorage.length")
                self.assertEqual(self.browser.script("return JSON.parse(document.body.dataset.result);", []), expected)
                self.assertEqual(self.posts, [])

    def test_storage_read_error_preserves_the_request(self) -> None:
        self.block_first = True
        self.open_sender()
        _ = self.browser.script("""
const script=document.createElement('script');
script.textContent="Storage.prototype.getItem=()=>{throw new Error('Unavailable');}";
document.body.append(script);
""", [])
        self.release.set()
        self.assertTrue(self.confirmed.wait(10))
        self.until("!document.querySelector('textarea').value && !saveOutbox.active.size")
        self.assertEqual(self.browser.script("return localStorage.length;", []), 1)
        self.navigate("/console")
        self.check_result()
