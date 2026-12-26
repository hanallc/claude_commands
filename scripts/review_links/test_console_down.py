"""Exercise the console during an outage on a private loopback server."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import cast, final, override
from unittest.mock import patch
from urllib.parse import parse_qs

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import list_records
from scripts.review_links import change_page, console, for_you_page, go_ledger, page_frame, pause_actions, send_hold
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, setUpModule as setUpModule
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox, write_workflow_fixture


STUDIO = """<!doctype html><meta charset=utf-8>
<style>body{color-scheme:dark;background:#121211;color:white;font:17px system-ui;margin:14px;height:200vh}
textarea,button{font:inherit}textarea{display:block;margin:16px 0;width:440px}</style>
<h2>The Studio</h2><h3>Show the disk page and its new alert</h3>
<textarea name="words">Include the free space.</textarea><button>Go</button>
<script>""" + page_frame.HELD_SEND_SCRIPT + pause_actions.SCRIPT + """
document.querySelector('button').onclick=async()=>{
 const body=new URLSearchParams({words:document.querySelector('textarea').value});
 await heldFetch.setting('/save',{method:'POST',body,itemName:document.querySelector('h3').textContent,buttonName:'Go'});
 document.body.dataset.saved='yes';
};
</script>"""


@final
class ConsoleDownTests(ReviewLinksServerFixture):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.servers: list[ThreadingHTTPServer] = []
        self.go_form = ""
        self.identities: list[str] = []
        self.responses: list[str] = []
        self.disk_down = False
        self.posts: list[bytes] = []
        self.health: list[float] = []
        self.first_read = threading.Event()
        self.first_answer = threading.Event()
        self.first_answer_broken = False
        self.release = threading.Event()
        self.release.set()

    @property
    def browser(self) -> MarionetteFirefox:
        return shared_firefox()

    @property
    def probe(self) -> ThreadingHTTPServer:
        return self.servers[-1]

    @override
    def setUp(self) -> None:
        super().setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_workflow_fixture(root)
        _ = (root / "review_links.conf").write_text("""
# range: 0.1..60
frame_retry_seconds=0.2
# whole: 1..
page_request_timeout_seconds=1
# range: 1..300
page_refresh_seconds=15
# whole: 1..
console_down.after_seconds=1
# whole: 1..
console_down.no_answer_seconds=2
# whole: 1..
console_down.ask_minutes=15
""")
        studio = console.ConsolePage("studio", "Studio", "clapperboard", "The Studio", console.AvailablePage("/studio"))
        with patch.dict(os.environ, CONF_DIR=str(root), USER_ZONE="Asia/Ho_Chi_Minh"):
            shell = console.render((studio,), console.AvailablePage("/rebuilds"))
        # The normal retry must come after the test deadline.
        shell = shell.replace(b"const delays=[1000,2000,5000,10000,15000]", b"const delays=[60000]")
        case = self
        @final
        class Handler(BaseHTTPRequestHandler):
            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

            def reply(self, body: bytes, status: int = 200, mime: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                _ = self.wfile.write(body)

            def reply_broken(self) -> None:
                self.send_response(503)
                self.send_header("Content-Length", "100")
                self.end_headers()
                _ = self.wfile.write(b'{')

            def do_GET(self) -> None:
                if self.path.startswith("/console/?"):
                    self.reply(shell, mime="text/html")
                elif self.path == "/studio":
                    self.reply(STUDIO.encode(), mime="text/html")
                elif self.path == "/nested":
                    nested = """<button>Go</button><script>""" + page_frame.HELD_SEND_SCRIPT + for_you_page.GO_SCRIPT + """
const listRequestSeconds=()=>10;
const native=window.fetch;
window.fetch=(path,options)=>{
 if(path==='/console/list-go' && !new URLSearchParams(options.body).has('delivery-mode'))
  document.body.dataset.covered=String(top.document.querySelector('#console-down').open);
 return native(path,options);
};
document.querySelector('button').onclick=async()=>{
 const data=new URLSearchParams('""" + case.go_form + """');
 const result=await sendGoAnswer('/console/list-go',data,()=>{},()=>{},()=>{},'Merge needsme to main.','Go');
 document.body.dataset.result=result?.state;
};
</script>"""
                    self.reply(nested.encode(), mime="text/html")
                elif self.path == "/console/health":
                    case.health.append(time.monotonic())
                    mode = case.responses.pop(0) if case.responses else ""
                    if mode == "broken":
                        self.reply_broken()
                        return
                    if mode == "old":
                        self.reply(b'{}', 404)
                        return
                    if mode == "refused":
                        self.reply(b'{"code":"console_down"}', 503)
                        return
                    if not case.first_read.is_set() and not case.release.is_set():
                        case.first_read.set()
                        _ = case.first_answer.wait(50)
                        if case.first_answer_broken:
                            self.reply_broken()
                            return
                    else:
                        _ = case.release.wait(50)
                    if case.disk_down:
                        self.reply(b'{"code":"console_down"}', 503)
                    else:
                        self.reply(b'{"ok":true}')
                else:
                    _ = case.release.wait(50)
                    self.reply(b'{}')

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == go_ledger.GO_PATH:
                    identity = self.headers[send_hold.REQUEST_HEADER]
                    # After the Go, the page asks for the result of its send.
                    is_go = "delivery-mode" not in parse_qs(body.decode())
                    if is_go:
                        case.identities.append(identity)
                    status, result = case.post(self.path, body.decode(), headers={send_hold.REQUEST_HEADER: identity})
                    if is_go and len(case.identities) == 1:
                        case.disk_down = True
                        self.close_connection = True
                        return
                    self.reply(result, status)
                    return
                if self.path == pause_actions.PATH:
                    _ = case.release.wait(10)
                if self.path == "/save":
                    if case.disk_down:
                        self.reply(b'{"code":"console_down"}', 503)
                        return
                    case.posts.append(body)
                self.reply(b'{"new":[]}')

        self.start_server(0, Handler)
        self.addCleanup(self.stop_server)
        self.addCleanup(self.release.set)
        self.addCleanup(self.first_answer.set)
        _ = self.enterContext(self.browser.single_origin_page(
            f"http://127.0.0.1:{self.probe.server_port}/console/?page=studio", 1440, 900, dark=True))
        # The tab opens at an empty page, so wait for the shell and for the Studio in its frame.
        end = time.monotonic() + TEST_HANG_GUARD_SECS
        while not self.browser.script("""
const frame=document.querySelector('#console-down') && document.querySelector('iframe');
return document.readyState==='complete' && frame?.contentDocument?.readyState==='complete'
 && Boolean(frame.contentDocument.querySelector('textarea'));
""", []):
            self.assertLess(time.monotonic(), end, "The console did not load.")
            time.sleep(0.02)

    def start_server(self, port: int, handler: type[BaseHTTPRequestHandler]) -> None:
        self.servers.append(ThreadingHTTPServer(("127.0.0.1", port), handler))
        threading.Thread(target=self.probe.serve_forever, args=(0.02,), daemon=True).start()

    def stop_server(self) -> None:
        self.probe.shutdown()
        self.probe.server_close()

    def press(self) -> None:
        _ = self.browser.script("""
const doc=document.querySelector('iframe').contentDocument;
doc.querySelector('button').click();
doc.querySelector('textarea').value='Keep this draft.';
doc.defaultView.scrollTo(0,90);
""", [])

    def until(self, condition: str) -> None:
        result = self.browser.command("WebDriver:ExecuteAsyncScript", {"script": """
const done=arguments[0], end=performance.now()+7500;
const dialog=document.getElementById('console-down'), frame=document.querySelector('iframe');
function inspect(){
 if(CONDITION) done(true);
 else if(performance.now()>end) done(false);
 else requestAnimationFrame(inspect);
}
inspect();
""".replace("CONDITION", condition), "args": []})
        self.assertTrue(cast(dict[str, object], result)["value"], condition)

    def set_network(self, online: bool) -> None:
        """Set the network state that the browser reports. The loopback server stays in reach."""
        _ = self.browser.script("""
const script=document.createElement('script');
script.textContent=`Object.defineProperty(navigator,'onLine',{configurable:true,value:${arguments[0]}});
dispatchEvent(new Event('${arguments[0] ? 'online' : 'offline'}'));`;
document.body.append(script);
""", [online])

    def shown_lines(self) -> list[str]:
        text = str(self.browser.script("return document.querySelector('dialog[open]').innerText;", []))
        return [line.strip() for line in re.sub(r"\d\d:\d\d \+07", "TIME", text).splitlines() if line.strip()]

    def label_width(self) -> object:
        return self.browser.script("""
return getComputedStyle(document.querySelector('#console-down dl>div')).gridTemplateColumns.split(' ')[0];
""", [])

    def shown_times(self) -> object:
        return self.browser.script("""
return ['#down-since-time','#down-ask-time'].map(id=>document.querySelector(id).textContent);
""", [])

    def add_hour(self) -> None:
        """Move the clock of the page, because the view shows only hours and minutes."""
        _ = self.browser.script("""
const script=document.createElement('script');
script.textContent='{const now=Date.now;Date.now=()=>now.call(Date)+3600000;}';
document.body.append(script);
""", [])

    def test_view_follows_the_cause(self) -> None:
        no_network = ["The Studio", "This device cannot reach the console since TIME", "This device has no network.",
                      "This page opens again by itself when this device reaches the console."]
        ask = "Ask in the builds tab in Herdr. That tab works without the console."
        no_answer = [*no_network[:2], no_network[3], "Repair", "If the console is down, builds gets an alert and repairs it.",
                     "Still no answer at TIME", ask]
        console_down = ["The Studio", "The console is down since TIME",
                        "You do not need to do anything. This page opens again by itself.",
                        "Repair", "builds gets an alert at once and repairs it.", "Still down at TIME", ask]
        port = self.probe.server_port
        handler = cast(type[BaseHTTPRequestHandler], self.probe.RequestHandlerClass)
        self.set_network(True)
        self.stop_server()
        self.start_read()
        self.until("dialog.open")
        self.assertEqual(self.shown_lines(), no_answer)
        self.assertEqual(self.label_width(), "240px")
        unreached = self.shown_times()
        self.add_hour()
        self.set_network(False)
        self.assertEqual(self.shown_lines(), no_network)
        self.assertEqual(self.shown_times(), unreached)
        self.assertEqual(self.browser.script("return getComputedStyle(document.querySelector('#console-down dl')).display;", []),
                         "none")
        # The answer proves the cause, also when the browser reports no network.
        self.disk_down = True
        self.start_server(port, handler)
        self.until("dialog.dataset.cause==='console_down'")
        self.assertEqual(self.shown_lines(), console_down)
        self.assertEqual(self.label_width(), "221px")
        # The first proof that the console is down starts a new time. An earlier failed save does not change it.
        down = self.shown_times()
        self.assertNotEqual(down, unreached)
        self.start_read_after_failure()
        self.assertEqual(self.shown_times(), down)
        self.add_hour()
        self.stop_server()
        self.until("dialog.dataset.cause==='no_network'")
        self.assertEqual(self.shown_lines(), no_network)
        unreached = self.shown_times()
        self.assertNotEqual(unreached, down)
        self.add_hour()
        self.set_network(True)
        self.assertEqual(self.shown_lines(), no_answer)
        self.assertEqual(self.shown_times(), unreached)
        self.disk_down = False
        self.start_server(port, handler)
        self.until("!dialog.open")

    def test_stopped_server_and_return(self) -> None:
        port = self.probe.server_port
        self.set_network(False)
        self.stop_server()
        self.press()
        self.until("dialog?.open")
        text = str(self.browser.script("return document.querySelector('dialog[open]').innerText;", []))
        self.assertIn("The Studio", text)
        self.assertRegex(text, r"This device cannot reach the console since \d\d:\d\d \+07")
        self.assertIn("This device has no network.", text)
        self.assertIn("Go on “Show the disk page and its new alert”, with your words, at ", text)
        self.assertIn("This browser keeps it and sends it when the console is back.", text)
        self.assertNotIn("Repair", text)
        self.assertNotIn("Ask in the builds tab in Herdr.", text)
        self.start_server(port, cast(type[BaseHTTPRequestHandler], self.probe.RequestHandlerClass))
        self.until("!dialog.open && frame.contentDocument.body.dataset.saved==='yes'")
        self.assertEqual(self.posts, [b"words=Include+the+free+space."])
        self.assertEqual(self.browser.script("""
const frame=document.querySelector('iframe');
return [frame.contentDocument.querySelector('textarea').value,frame.contentWindow.scrollY];
""", []), ["Keep this draft.", 90])

    def test_nested_go_after_lost_reply(self) -> None:
        keeper, _, item, _, self.go_form = self.go_fixture()
        _ = self.enterContext(patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()))
        _ = self.browser.script("""
const doc=document.querySelector('iframe').contentDocument, nested=doc.createElement('iframe');
nested.onload=()=>nested.contentDocument.querySelector('button').click();
nested.src='/nested';
doc.body.append(nested);
""", [])
        self.until("dialog.open")
        ledger, = self.go_ledger_records()
        saved = list_records.load(keeper.id, item.id)
        self.assertEqual(saved.asks[0].go_id, ledger.stem)
        self.assertFalse(saved.asks[0].is_open)
        self.assertEqual(len(self.identities), 1)
        self.assertTrue(send_hold.valid_hold_id(self.identities[0]))
        self.disk_down = False
        nested = "frame.contentDocument.querySelector('iframe').contentDocument.body.dataset"
        self.until(f"!dialog.open && {nested}.result==='sent'")
        self.assertEqual(self.browser.script(f"const frame=document.querySelector('iframe');return {nested}.covered;", []), "true")
        self.assertEqual(self.identities, [self.identities[0]] * 2)
        self.assertEqual(self.go_ledger_records(), [ledger])
        self.assertEqual(list_records.load(keeper.id, item.id).log, saved.log)

    def test_disk_cannot_write(self) -> None:
        self.disk_down = True
        self.press()
        self.until("dialog?.open")
        self.assertGreaterEqual(self.health[-1]-self.health[0], 0.95)
        self.assertEqual(self.posts, [])
        self.disk_down = False
        self.until("!dialog.open && frame.contentDocument.body.dataset.saved==='yes'")

    def start_read(self) -> None:
        _ = self.browser.script("""
const body=document.body;
new MutationObserver(()=>body.dataset.shown='yes').observe(
 document.querySelector('#console-down'),{attributes:true,attributeFilter:['open']});
const script=document.createElement('script');
script.textContent="fetch('/read').then(()=>document.body.dataset.read='yes',()=>document.body.dataset.read='failed')";
body.append(script);
""", [])

    def test_broken_health_and_older_server(self) -> None:
        self.responses = ["broken"] * 12
        self.start_read_after_failure()
        self.until("dialog.open")
        self.responses = ["old"]
        self.until("!dialog.open")
        # The same save failed before the console answered, so its time is not the start of the new outage.
        self.responses = ["refused"] * 12
        self.start_read_after_failure()
        self.until("dialog.open")
        self.assertFalse(self.browser.script("""
return document.querySelector('#down-since-time').textContent===document.body.dataset.expected+' +07';
""", []))
        self.responses = ["old"]
        self.until("!dialog.open")

    def start_read_after_failure(self) -> None:
        _ = self.browser.script("""
const script=document.createElement('script');
script.textContent=`{
 const failedAt=Date.now()-3600000;
 document.body.dataset.expected=new Date(failedAt+7*3600000).toISOString().slice(11,16);
 dispatchEvent(new CustomEvent('console-save-failed',{detail:{failedAt,code:'console_down'}}));
}`;
document.body.append(script);
""", [])

    def test_last_press_and_keys(self) -> None:
        self.disk_down = True
        _ = self.browser.script("""
document.querySelector('[data-title][aria-current]').dataset.title='Builds';
const doc=document.querySelector('iframe').contentDocument;
const script=document.createElement('script');
script.textContent=`
addEventListener('message',e=>{if(e.data==='console-space') document.body.dataset.paused='yes';});
const original=top.Storage.prototype.setItem;
top.Storage.prototype.setItem=()=>{throw new Error('Full');};
document.querySelector('button').click();
top.Storage.prototype.setItem=original;`;
doc.body.append(script);
""", [])
        # The server applied this press. Only its confirmation remains.
        _ = self.browser.script("""
localStorage.setItem('console-save:applied',JSON.stringify({id:'applied',stored:true,final:{},button:'Applied',pressedAt:Date.now()+3600000}));
""", [])
        self.start_read_after_failure()
        self.until("dialog.open")
        # The browser could not store this press. Only the open page keeps it.
        self.assertIn("Go on “Show the disk page and its new alert”, with your words, at ",
                      str(self.browser.script("return document.querySelector('#down-press').innerText;", [])))
        self.assertEqual(self.browser.script("""
const dialog=document.querySelector('#console-down');
const expected=document.body.dataset.expected;
for(const key of ['Escape','Space']) dialog.dispatchEvent(new KeyboardEvent('keydown',{key,code:key,bubbles:true}));
return [dialog.querySelector('h2').textContent,dialog.querySelector('#down-since-time').textContent===expected+' +07'];
""", []), ["The Studio", True])
        for body, label in (("answer=Blue&words=", "Blue"), ("words=picture-id", "Delete picture")):
            _ = self.browser.script("""
const doc=document.querySelector('iframe').contentDocument;
const script=document.createElement('script');
script.textContent=`{
 const button=document.createElement('button');
 button.setAttribute('aria-label','${arguments[1]}');
 document.body.append(button);
 button.onclick=()=>heldFetch.setting('/save',{method:'POST',body:new URLSearchParams('${arguments[0]}'),itemName:'The disk'});
 button.click();
}`;
doc.body.append(script);
""", [body, label])
            self.until(f"dialog.querySelector('#down-press b').textContent==='{label}'")
            self.assertNotIn("with your words", str(self.browser.script("return document.querySelector('#down-press').innerText;", [])))
        self.assertEqual(self.browser.script("""
return [document.getElementById('console-shell').classList.contains('collapsed'),
 Boolean(document.querySelector('iframe').contentDocument.body.dataset.paused)];
""", []), [False, False])
        self.release.clear()
        self.first_answer.set()
        _ = self.browser.script("""
const doc=document.querySelector('iframe').contentDocument;
const script=document.createElement('script');
script.textContent=`
document.body.insertAdjacentHTML('beforeend','<div data-staff-id="123"><span class="org-name">builds</span></div>');
pauseAction({verb:'pause',target:'123'});`;
doc.body.append(script);
""", [])
        self.until("dialog.querySelector('#down-press').innerText.includes('Pause on “builds”')")
        self.release.set()
        self.until("dialog.querySelector('#down-press b').textContent==='Delete picture'")
        _ = self.browser.script("localStorage.removeItem('console-save:applied');", [])
        self.disk_down = False
        self.until("!dialog.open")

    def test_short_restart(self) -> None:
        port = self.probe.server_port
        self.stop_server()
        self.start_read()
        self.until("document.body.dataset.read==='failed'")
        self.start_server(port, cast(type[BaseHTTPRequestHandler], self.probe.RequestHandlerClass))
        self.until("performance.getEntriesByName(location.origin+'/console/health').some(e=>e.responseStatus===200)")
        self.assertIsNone(self.browser.script("return document.body.dataset.shown;", []))

    def test_slow_page_and_health(self) -> None:
        self.release.clear()
        self.start_read()
        self.assertTrue(self.first_read.wait(5))
        threading.Timer(1.3, self.first_answer.set).start()
        threading.Timer(1.4, self.release.set).start()
        self.until("document.body.dataset.read==='yes'")
        self.assertIsNone(self.browser.script("return document.body.dataset.shown;", []))

    def test_silence_after_refusal(self) -> None:
        self.responses = ["refused"]
        self.release.clear()
        self.start_read_after_failure()
        self.assertTrue(self.first_read.wait(3))
        self.responses = ["refused"] * 200
        self.until("dialog.open")
        self.assertGreaterEqual(len(self.health), 3)
        self.assertGreaterEqual(time.monotonic()-self.health[1], 2.95)
        self.until("dialog.dataset.cause==='console_down'")
        # The silent read fails after a newer read got console_down. It must not change the cause.
        _ = self.browser.script("""
const body=document.body, dialog=document.querySelector('#console-down');
new MutationObserver(()=>{if(dialog.dataset.cause!=='console_down') body.dataset.changed=dialog.dataset.cause;}).observe(
 dialog,{attributes:true,attributeFilter:['data-cause']});
setTimeout(()=>body.dataset.checked='yes',550);
""", [])
        self.first_answer_broken = True
        self.first_answer.set()
        self.until("document.body.dataset.checked==='yes'")
        self.assertIsNone(self.browser.script("return document.body.dataset.changed;", []))
        self.responses = []
        self.release.set()
        self.until("!dialog.open")
        self.until("performance.getEntriesByName(location.origin+'/console/health').length>=3")

    def test_silent_server_and_late_answer(self) -> None:
        self.release.clear()
        self.start_read()
        self.until("dialog?.open")
        self.assertGreaterEqual(time.monotonic()-self.health[0], 2.95)
        self.assertGreaterEqual(len(self.health), 2)
        self.assertGreaterEqual(self.health[1]-self.health[0], 1.95)
        self.assertTrue(self.browser.script("return document.querySelector('#down-press').hidden;", []))
        _ = self.browser.script("setTimeout(()=>document.body.dataset.checked='yes',550);", [])
        self.until("document.body.dataset.checked==='yes'")
        self.assertEqual(len(self.health), 2)
        self.first_answer.set()
        self.until("!dialog.open")
        self.release.set()
        self.until("document.body.dataset.read==='yes' && "
                   + "performance.getEntriesByName(location.origin+'/console/health').length>=2")
