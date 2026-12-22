"""Exercise the console during an outage on a private loopback server."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import cast, final, override
import unittest
from unittest.mock import patch

from scripts.review_links import console, save_outbox
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox, write_workflow_fixture


STUDIO = """<!doctype html><meta charset=utf-8>
<style>body{color-scheme:dark;background:#121211;color:white;font:17px system-ui;margin:14px;height:200vh}
textarea,button{font:inherit}textarea{display:block;margin:16px 0;width:440px}</style>
<h2>The Studio</h2><h3>Show the disk page and its new alert</h3>
<textarea>Include the free space.</textarea><button>Go</button>
<script>""" + save_outbox.SCRIPT + """
document.querySelector('button').onclick=async()=>{
 const body=new URLSearchParams({words:document.querySelector('textarea').value});
 const entry=saveOutbox.start('go','/save',new Headers(),String(body),document.querySelector('h3').textContent,'Go');
 await saveOutbox.post(entry);
 await saveOutbox.confirm(entry);
 document.body.dataset.saved='yes';
};
</script>"""


@final
class ConsoleDownTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.servers: list[ThreadingHTTPServer] = []
        self.disk_down = False
        self.posts: list[bytes] = []
        self.health: list[float] = []
        self.first_read = threading.Event()
        self.first_answer = threading.Event()
        self.release = threading.Event()
        self.release.set()

    @property
    def browser(self) -> MarionetteFirefox:
        return shared_firefox()

    @property
    def server(self) -> ThreadingHTTPServer:
        return self.servers[-1]

    @override
    def setUp(self) -> None:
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
        case = self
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

            def do_GET(self) -> None:
                if self.path.startswith("/console/?"):
                    self.reply(shell, mime="text/html")
                elif self.path == "/studio":
                    self.reply(STUDIO.encode(), mime="text/html")
                elif self.path == "/console/health":
                    case.health.append(time.monotonic())
                    if len(case.health) == 1 and not case.release.is_set():
                        case.first_read.set()
                        _ = case.first_answer.wait(10)
                    else:
                        _ = case.release.wait(10)
                    if case.disk_down:
                        self.reply(b'{"code":"console_down"}', 503)
                    else:
                        self.reply(b'{"ok":true}')
                else:
                    _ = case.release.wait(10)
                    self.reply(b'{}')

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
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
            f"http://127.0.0.1:{self.server.server_port}/console/?page=studio", 1440, 900, dark=True))

    def start_server(self, port: int, handler: type[BaseHTTPRequestHandler]) -> None:
        self.servers.append(ThreadingHTTPServer(("127.0.0.1", port), handler))
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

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

    def test_stopped_server_and_return(self) -> None:
        port = self.server.server_port
        self.stop_server()
        self.press()
        self.until("dialog?.open")
        text = str(self.browser.script("return document.querySelector('dialog[open]').innerText;", []))
        self.assertIn("The Studio", text)
        self.assertRegex(text, r"The console is down since \d\d:\d\d \+07")
        self.assertIn("Go on “Show the disk page and its new alert”, with your words, at ", text)
        self.assertIn("This browser keeps it and sends it when the console is back.", text)
        self.assertIn("Ask in the builds tab in Herdr.", text)
        self.start_server(port, cast(type[BaseHTTPRequestHandler], self.server.RequestHandlerClass))
        self.until("!dialog.open && frame.contentDocument.body.dataset.saved==='yes'")
        self.assertEqual(self.posts, [b"words=Include+the+free+space."])
        self.assertEqual(self.browser.script("""
const frame=document.querySelector('iframe');
return [frame.contentDocument.querySelector('textarea').value,frame.contentWindow.scrollY];
""", []), ["Keep this draft.", 90])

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

    def test_short_restart(self) -> None:
        port = self.server.server_port
        self.stop_server()
        self.start_read()
        self.until("document.body.dataset.read==='failed'")
        self.start_server(port, cast(type[BaseHTTPRequestHandler], self.server.RequestHandlerClass))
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

    def test_silent_server_and_late_answer(self) -> None:
        self.release.clear()
        self.start_read()
        self.until("dialog?.open")
        self.assertGreaterEqual(time.monotonic()-self.health[0], 2.95)
        self.assertGreaterEqual(len(self.health), 2)
        self.assertGreaterEqual(self.health[1]-self.health[0], 1.95)
        self.assertTrue(self.browser.script("return document.querySelector('#down-press').hidden;", []))
        self.first_answer.set()
        self.until("!dialog.open")
        self.release.set()
        self.until("document.body.dataset.read==='yes' && "
                   + "performance.getEntriesByName(location.origin+'/console/health').length>=2")
