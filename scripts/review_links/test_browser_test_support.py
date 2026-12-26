"""Tests of the shared browser helpers."""
from __future__ import annotations

import io
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, nullcontext, suppress
from http.server import BaseHTTPRequestHandler
from itertools import count
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.review_links.server_test_support import JoiningHTTPServer
from scripts.lib.process_group import STOP_WAIT_SECONDS
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.socket_test_support import BROWSER_PREFIX, ShortSocketDirectory, shared_socket_directory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import browser_test_support, page_chrome

DEV_SHM = "/dev/shm/"


class StartRefused(Exception):
    """Stop a browser start after its process call."""


class SharedBrowserEnvironmentTests(unittest.TestCase):
    def test_shared_browsers_start_without_the_environment_patch_of_a_test(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cache = str(Path(temporary) / "cache")
            chrome_root = Path(temporary) / "chrome"
            chrome_root.mkdir()
            with (patch.dict(os.environ, {"XDG_CACHE_HOME": cache, "TEST_BROWSER_VALUE": "kept"}),
                  patch("subprocess.Popen", side_effect=StartRefused) as start,
                  patch("tempfile.mkdtemp", return_value=str(chrome_root))):
                with self.assertRaises(StartRefused):
                    _ = browser_test_support.MarionetteFirefox(Path(temporary))
                with self.assertRaises(StartRefused):
                    _ = page_chrome.PageChrome("chrome", ())
        environments = [cast(dict[str, str], call.kwargs["env"]) for call in start.call_args_list]
        process_cache = page_chrome.PROCESS_BROWSER_FOLDERS["XDG_CACHE_HOME"]
        self.assertNotEqual(process_cache, cache)
        self.assertEqual([(environment.get("XDG_CACHE_HOME"), environment["TEST_BROWSER_VALUE"]) for environment in environments],
                         [(process_cache, "kept")] * 2)


class ChromeStartTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_cleanup_discards_session_storage_written_on_pagehide(self) -> None:
        browser = browser_test_support.shared_chrome(self)
        with tempfile.TemporaryDirectory() as root:
            page = Path(root) / "page.html"
            _ = page.write_text("""<script>
                addEventListener('pagehide', () => sessionStorage.setItem('draft', 'previous test'));
            </script>""")
            browser.navigate(page.as_uri())
            browser.close_test_pages()
            browser.navigate(page.as_uri())
            reply = browser.command("Runtime.evaluate", {"expression": "sessionStorage.getItem('draft')",
                                                         "returnByValue": True}, browser.session)
            self.assertIsNone(cast(dict[str, object], reply["result"])["value"])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_cleanup_keeps_the_tab_after_dom_removes_its_script(self) -> None:
        browser = browser_test_support.shared_chrome(self)
        target = browser.target
        with tempfile.TemporaryDirectory() as root:
            page = Path(root) / "page.html"
            _ = page.write_text('<p id="marker">Local page</p>')
            result = browser.dom(page, "marker", reduced_motion=True, window_size=(900, 700))
            self.assertIn("Local page", result.stdout)
            browser.close_test_pages()
            self.assertEqual(browser.target, target)
            browser.navigate(page.as_uri())
            _ = browser.command("Runtime.evaluate", {"expression": "sessionStorage.setItem('x', '1')"}, browser.session)
            browser.close_test_pages()
            self.assertNotEqual(browser.target, target)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_server_closes_connections_after_aborted_fetches(self) -> None:
        browser = browser_test_support.shared_chrome(self)
        connections: list[socket.socket] = []

        class Page(BaseHTTPRequestHandler):
            @override
            def handle(self) -> None:
                connection = cast(socket.socket, self.connection)
                connections.append(connection)
                connection.settimeout(10)
                with suppress(ConnectionError):
                    super().handle()

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                _ = self.wfile.write(b'<link rel="icon" href="data:,">')

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        server = JoiningHTTPServer(("127.0.0.1", 0), Page)
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            browser.navigate(f"http://127.0.0.1:{server.server_port}/")
            # Vary the abort time so Chrome can connect before it sends a request.
            script = """(async () => {
                async function step(i) {
                    const controller = new AbortController();
                    const reply = fetch('/' + i, {signal: controller.signal}).catch(() => {});
                    if (i % 5 === 1) await Promise.resolve();
                    if (i % 5 >= 2) await new Promise(resolve => setTimeout(resolve, i % 5 - 2));
                    controller.abort();
                    await reply;
                }
                for (let i = 0; i < 300; i += 6)
                    await Promise.all(Array.from({length: 6}, (_, j) => step(i + j)));
            })()"""
            result = browser.command("Runtime.evaluate", {"expression": script, "awaitPromise": True}, browser.session)
            self.assertNotIn("exceptionDetails", result)
            self.assertGreater(len(connections), 1)
            _ = browser.command("Target.createTarget", {"url": "about:blank", "browserContextId": browser.context})
        finally:
            server.shutdown()
            worker.join()
            try:
                browser.close_test_pages()
                closer = threading.Thread(target=server.server_close)
                closer.start()
                closer.join(8)
                self.assertFalse(closer.is_alive(), "A Chrome connection still blocks server_close")
            finally:
                for connection in connections:
                    with suppress(OSError):
                        connection.shutdown(socket.SHUT_RDWR)
                server.server_close()

        self.assertEqual([tab["targetId"] for tab in browser.tabs()], [browser.target])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_cleanup_removes_scripts_from_later_documents(self) -> None:
        browser = browser_test_support.shared_chrome(self)
        _ = browser.command("Page.addScriptToEvaluateOnNewDocument",
                            {"source": "window.fixtureScript = true"}, browser.session)

        def script_ran() -> object:
            browser.navigate("data:text/html,<title>Fixture</title>")
            reply = browser.command("Runtime.evaluate", {"expression": "window.fixtureScript === true",
                                                         "returnByValue": True}, browser.session)
            return cast(dict[str, object], reply["result"])["value"]

        self.assertIs(script_ran(), True)
        browser.close_test_pages()
        self.assertIs(script_ran(), False)

    def test_the_first_chrome_command_waits_for_a_cold_start(self) -> None:
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        self.addCleanup(os.close, write_end)
        process = Mock(stdin=Mock(fileno=Mock(return_value=write_end)))
        with (tempfile.TemporaryDirectory() as temporary,
              patch.object(browser_test_support, "start_pipe_chrome", return_value=(process, page_chrome.NoSocketFolder())),
              patch.object(browser_test_support.Chrome, "command", side_effect=StartRefused) as command):
            with self.assertRaises(StartRefused):
                _ = browser_test_support.Chrome(Path(temporary))
        self.assertEqual(command.call_args_list[0].args[0], "Target.createBrowserContext")
        self.assertEqual(command.call_args_list[0].kwargs.get("timeout"), TEST_HANG_GUARD_SECS)


class MarionettePortTests(unittest.TestCase):
    def startup_connection(self) -> tuple[Mock, Mock]:
        messages = (b"{}", b'[1,1,null,{"capabilities":{"pageLoadStrategy":"none"}}]', b'[1,2,null,{"value":"window"}]')
        reader = io.BytesIO(b"".join(str(len(message)).encode() + b":" + message for message in messages))
        command_timeout = Mock()
        connection = Mock(spec=socket.socket, makefile=Mock(return_value=reader), settimeout=command_timeout)
        return Mock(return_value=nullcontext(connection)), command_timeout

    def test_the_review_firefox_start_uses_the_hang_guard(self) -> None:
        from scripts.review_links.test_review_page import ReviewPageTests

        connect, command_timeout = self.startup_connection()
        with tempfile.TemporaryFile() as output:
            _ = output.write(b"Listening on port 2828\n")
            _ = output.seek(0)
            process = Mock(spec=ManagedProcess, stdout=output)
            select_output = Mock(return_value=[object()])
            selector = Mock(select=select_output)
            with (patch("selectors.DefaultSelector", return_value=nullcontext(selector)),
                  patch.object(socket, "create_connection", connect),
                  patch.object(time, "monotonic", return_value=100),
                  ReviewPageTests.marionette_commands(process)):
                command_timeout.assert_called_once_with(45)
        select_output.assert_called_once_with(timeout=TEST_HANG_GUARD_SECS)
        connect.assert_called_once_with(("127.0.0.1", 2828), timeout=TEST_HANG_GUARD_SECS)

    def test_the_shared_firefox_start_uses_the_hang_guard(self) -> None:
        process = Mock(spec=ManagedProcess)
        connect, command_timeout = self.startup_connection()
        with (tempfile.TemporaryDirectory() as temporary,
              patch.object(browser_test_support, "launch", return_value=process),
              patch.object(browser_test_support, "marionette_port", return_value=2828) as port,
              patch.object(socket, "create_connection", connect),
              patch.object(time, "monotonic", return_value=100)):
            root = Path(temporary)
            browser = browser_test_support.MarionetteFirefox(root)
            self.addCleanup(browser.close)
            port.assert_called_once_with(root, process, 100 + TEST_HANG_GUARD_SECS)
            connect.assert_called_once_with(("127.0.0.1", 2828), timeout=TEST_HANG_GUARD_SECS)
            command_timeout.assert_called_once_with(45)

    def test_firefox_launch_uses_a_private_folder_for_the_startup_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run = Path(temporary)
            with (patch.dict(os.environ, {"TMPDIR": temporary}),
                  patch("subprocess.Popen", side_effect=StartRefused) as start):
                with self.assertRaises(StartRefused):
                    _ = browser_test_support.MarionetteFirefox(run)
            environment = cast(dict[str, str], start.call_args.kwargs["env"])
            folder = Path(environment["TMPDIR"])
            self.assertEqual(folder.parent, run / "firefox")
            self.assertTrue(folder.is_dir())

    def test_the_port_wait_reads_the_port_that_firefox_writes_after_it_creates_the_empty_file(self) -> None:
        # Firefox creates the port file empty and then writes the port. An empty read is not the port.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            port_file = root / "firefox" / "MarionetteActivePort"
            port_file.parent.mkdir()
            _ = port_file.write_text("")

            def write_port(_seconds: float) -> None:
                _ = port_file.write_text("2828")

            # Firefox runs: its process has no exit status yet.
            firefox = Mock(spec=ManagedProcess, poll=Mock(return_value=None))
            with patch.object(time, "sleep", side_effect=write_port) as sleep:
                port = browser_test_support.marionette_port(root, firefox, time.monotonic() + 30)
        self.assertEqual((port, sleep.call_count), (2828, 1))


@unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
class FirefoxNavigationTests(unittest.TestCase):
    def fixture_page(self) -> str:
        class Page(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                if self.path == "/image.svg":
                    self.send_header("Content-Type", "image/svg+xml")
                    body = f'<svg xmlns="http://www.w3.org/2000/svg" width="{next(images)}" height="1"/>'
                else:
                    self.send_header("Content-Type", "text/html")
                    body = "Page"
                    if self.path == "/reply":
                        body = str(next(replies))
                self.send_header("Cache-Control", "max-age=3600")
                self.end_headers()
                _ = self.wfile.write(body.encode())

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        images = count(1)
        replies = count(1)
        server = self.enterContext(JoiningHTTPServer(("127.0.0.1", 0), Page))
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join, TEST_HANG_GUARD_SECS)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/"

    def test_each_page_has_empty_storage_and_fresh_replies(self) -> None:
        read = """
return (async () => [document.cookie, localStorage.length, sessionStorage.length,
                    (await indexedDB.databases()).length, (await caches.keys()).length])();
"""
        replies = """
return (async () => {
    const image = new Image();
    image.src = "/image.svg";
    await image.decode();
    return [await (await fetch("/reply")).text(), image.naturalWidth];
})();
"""
        for method in ("page", "single_origin_page"):
            with self.subTest(method=method):
                destination = self.fixture_page()
                browser = browser_test_support.shared_firefox()
                open_page = browser.page if method == "page" else browser.single_origin_page
                with open_page(destination, 960, 480):
                    browser.wait_for_load(destination)
                    _ = browser.script("""
document.cookie = "test=yes";
localStorage.test = sessionStorage.test = "yes";
return (async () => {
    const cache = await caches.open("test");
    await cache.put("/entry", new Response("yes"));
    await new Promise((resolve, reject) => {
        const request = indexedDB.open("test");
        request.onerror = () => reject(request.error);
        request.onsuccess = () => { request.result.close(); resolve(); };
    });
})();
""", [])
                    self.assertEqual(browser.script(read, []), ["test=yes", 1, 1, 1, 1])
                    self.assertEqual(browser.script(replies, []), ["1", 1])
                with open_page(destination, 960, 480):
                    browser.wait_for_load(destination)
                    self.assertEqual(browser.script(read, []), ["", 0, 0, 0, 0])
                    self.assertEqual(browser.script(replies, []), ["2", 2])

    def test_file_navigation_keeps_the_initial_process(self) -> None:
        browser = browser_test_support.shared_firefox()
        command = browser.command
        initial: list[int] = []

        def process_id() -> int:
            _ = command("Marionette:SetContext", {"value": "chrome"})
            try:
                return cast(int, browser.script("return gBrowser.selectedBrowser.browsingContext.currentWindowGlobal.osPid;", []))
            finally:
                _ = command("Marionette:SetContext", {"value": "content"})

        def record_process(method: str, parameters: dict[str, object] | None = None) -> object:
            if method == "WebDriver:Navigate":
                initial.append(process_id())
            return command(method, parameters)

        with tempfile.TemporaryDirectory() as folder, patch.object(browser, "command", record_process):
            page = Path(folder) / "page.html"
            _ = page.write_text("<title>File</title>")
            with browser.page(page.as_uri(), 960, 480):
                browser.wait_for_load(page.as_uri())
                self.assertEqual(initial, [process_id()])

    def test_second_tab_and_window_share_the_page_storage(self) -> None:
        browser = browser_test_support.shared_firefox()

        def window_count() -> int:
            _ = browser.command("Marionette:SetContext", {"value": "chrome"})
            try:
                return cast(int, browser.script('return Array.from(Services.wm.getEnumerator("navigator:browser")).length;', []))
            finally:
                _ = browser.command("Marionette:SetContext", {"value": "content"})

        destination = self.fixture_page()
        with browser.page(destination, 960, 480):
            browser.wait_for_load(destination)
            _ = browser.script('localStorage.test = "yes";', [])
            first = cast(dict[str, str], browser.command("WebDriver:GetWindowHandle"))["value"]
            for kind in ("tab", "window"):
                with self.subTest(kind=kind):
                    before = window_count()
                    second = browser.open_window(kind)
                    _ = browser.command("WebDriver:SwitchToWindow", {"handle": second})
                    try:
                        self.assertEqual(window_count(), before + (1 if kind == "window" else 0))
                        _ = browser.command("WebDriver:Navigate", {"url": destination})
                        browser.wait_for_load(destination)
                        self.assertEqual(browser.script("return localStorage.test;", []), "yes")
                    finally:
                        _ = browser.command("WebDriver:CloseWindow")
                        _ = browser.command("WebDriver:SwitchToWindow", {"handle": first})

    def test_back_and_forward_work_without_stored_visits(self) -> None:
        browser = browser_test_support.shared_firefox()
        first = self.fixture_page()
        second = first + "second"
        with browser.page(first, 960, 480):
            browser.wait_for_load(first)
            _ = browser.command("WebDriver:Navigate", {"url": second})
            browser.wait_for_load(second)
            _ = browser.command("WebDriver:Back")
            browser.wait_for_load(first)
            _ = browser.command("WebDriver:Forward")
            browser.wait_for_load(second)
            _ = browser.command("Marionette:SetContext", {"value": "chrome"})
            try:
                visits = browser.script("""
const {PlacesUtils} = ChromeUtils.importESModule("resource://gre/modules/PlacesUtils.sys.mjs");
return Promise.all([Services.prefs.getBoolPref("places.history.enabled"),
                    PlacesUtils.history.hasVisits(arguments[0]), PlacesUtils.history.hasVisits(arguments[1])]);
""", [first, second])
                self.assertEqual(visits, [False, False, False])
            finally:
                _ = browser.command("Marionette:SetContext", {"value": "content"})

    def test_both_sessions_report_no_page_load_wait(self) -> None:
        from scripts.review_links.review_links_test_support import ReviewPageFixture

        self.assertEqual(browser_test_support.shared_firefox().page_load_strategy, "none")
        with ReviewPageFixture.start_firefox() as review:
            self.assertEqual(review.page_load_strategy, "none")

    def test_navigation_returns_before_the_image_loads(self) -> None:
        requested = threading.Event()
        release = threading.Event()
        expired = threading.Event()

        class Page(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/image":
                    requested.set()
                    if not release.wait(10):
                        expired.set()
                    self.send_response(204)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                _ = self.wfile.write(b'<img src="/image">')

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        browser = browser_test_support.shared_firefox()
        with JoiningHTTPServer(("127.0.0.1", 0), Page) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                destination = f"http://127.0.0.1:{server.server_port}/"
                with browser.page(destination, 960, 480):
                    self.assertTrue(requested.wait(10), "Firefox did not request the image.")
                    self.assertFalse(expired.is_set(), "Navigation waited for the image.")
                    release.set()
                    browser.wait_for_load(destination)
            finally:
                release.set()
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    def test_missing_probe_result_reports_the_page_state(self) -> None:
        with self.assertRaisesRegex(AssertionError, "Firefox did not post") as failure:
            _ = browser_test_support.firefox_probe_results(b"<p>No result</p>", timeout=2)
        message = str(failure.exception)
        for fact in ("readyState", "frameReadyState", "visibilityState"):
            self.assertRegex(message, rf"'{fact}': ('[^']+'|None)")
        for fact in ("hasFocus", "requestAnimationFrame"):
            self.assertRegex(message, rf"'{fact}': (True|False)")
        for fact in ("memory ", "cpu ", "Firefox log:"):
            self.assertIn(fact, message)

    def test_stalled_command_names_the_method_and_wait(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            browser = browser_test_support.MarionetteFirefox(Path(root))
            try:
                browser.connection.settimeout(0.2)
                with self.assertRaisesRegex(TimeoutError, r"last command WebDriver:ExecuteAsyncScript, waited [0-9.]+ s"):
                    _ = browser.command("WebDriver:ExecuteAsyncScript", {"script": "return;", "args": []})
            finally:
                browser.close()


class BrowserCleanupTests(unittest.TestCase):
    def test_interrupt_ends_ownership_before_the_socket_folder_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as fixture:
            root = Path(temporary)
            config = root / "config"
            _ = write_config_fixture(config / "build_folders.conf")
            fixture.enter_context(patch.dict(os.environ, {"CONF_DIR": str(config)}))
            sockets = ShortSocketDirectory(BROWSER_PREFIX, system_root=root)
            folder = Path(sockets.name)
            with launch([sys.executable, "-c", "import sys; sys.stdin.read()"],
                        stdin=subprocess.PIPE) as process:
                browser = page_chrome.Browser(process, sockets)
                cleanup = sockets.cleanup
                wait = process.wait

                def cleanup_after_exit() -> None:
                    self.assertIsNotNone(process.poll())
                    cleanup()

                def interrupt_wait(timeout: float | None = None) -> int:
                    if timeout == STOP_WAIT_SECONDS:
                        raise KeyboardInterrupt
                    return wait(timeout)

                try:
                    with (patch.object(process, "send_group_signal"),
                          patch.object(process, "wait", side_effect=interrupt_wait),
                          patch.object(sockets, "cleanup", side_effect=cleanup_after_exit)):
                        with self.assertRaises(KeyboardInterrupt):
                            browser.close()
                    self.assertTrue(browser.closed)
                    self.assertIsNotNone(process.poll())
                    self.assertFalse(folder.exists())
                    browser.close()
                finally:
                    process.close()
                    cleanup()


def dev_shm_files(group: int) -> set[str]:
    """Name the files directly in DEV_SHM that the processes of one group map or hold open.

    A gate TMPDIR can be under DEV_SHM. Files in that TMPDIR are not shared memory files.
    """
    paths: set[str] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            if int((entry / "stat").read_text().rsplit(") ", 1)[1].split()[2]) != group:
                continue
            paths.update(line.split(maxsplit=5)[5] for line in (entry / "maps").read_text().splitlines()
                         if f" {DEV_SHM}" in line)
            paths.update(os.readlink(descriptor) for descriptor in (entry / "fd").iterdir())
        except (OSError, IndexError, ValueError):
            continue
    files = {path.removesuffix(" (deleted)") for path in paths}
    return {file for file in files if file.startswith(DEV_SHM) and "/" not in file.removeprefix(DEV_SHM)}


@unittest.skipUnless(shutil.which("google-chrome") and Path("/proc/self/maps").exists(), "The test needs Chrome on Linux")
class ChromeSharedMemoryTests(unittest.TestCase):
    def test_test_chrome_writes_no_shared_memory_file_to_dev_shm(self) -> None:
        # A shared memory file stays when Chrome stops before it unlinks the file. A file Chrome never makes cannot stay.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chrome = browser_test_support.Chrome(root)
            try:
                fixture = dev_shm_files(chrome.process.pid)
            finally:
                chrome.close()
            page = page_chrome.PageChrome("google-chrome", ())
            try:
                shared = dev_shm_files(page.process.pid)
            finally:
                page.close()
        self.assertEqual((fixture, shared), (set(), set()))


@unittest.skipUnless(shutil.which("google-chrome"), "The test needs Chrome")
class SharedChromeLifetimeTests(unittest.TestCase):
    def test_chrome_starts_when_the_session_bus_does_not_answer(self) -> None:
        with (shared_socket_directory() as temporary,
              socket.socket(socket.AF_UNIX) as bus, ExitStack() as cleanup):
            root = Path(temporary)
            address = root / "bus"
            bus.bind(str(address))
            bus.listen()
            with patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={address}"}):
                chrome = browser_test_support.Chrome(root)
                _ = cleanup.callback(chrome.close)
            self.assertEqual(select.select([bus], [], [], 0)[0], [])

    def test_chrome_keeps_its_temporary_folder_when_the_first_fixture_ends(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as cleanup:
            root = Path(temporary)
            # Chrome closes after the first fixture ends. Keep the removal rules available until then.
            config = root / "config"
            _ = write_config_fixture(config / "build_folders.conf")
            cleanup.enter_context(patch.dict(os.environ, {"CONF_DIR": str(config)}))
            with tempfile.TemporaryDirectory(prefix="move-") as fixture:
                source = Path(fixture)
                first_config = source / "config"
                _ = write_config_fixture(first_config / "build_folders.conf", f"roots.system={source}\n")
                with (patch.dict(os.environ, {"CONF_DIR": str(first_config), "XDG_CONFIG_HOME": str(first_config)}),
                      patch.object(page_chrome, "launch", wraps=launch) as start):
                    chrome = browser_test_support.Chrome(root)
                    _ = cleanup.callback(chrome.close)
                environment = cast(dict[str, str], start.call_args.kwargs["env"])
                socket_folder = Path(environment["TMPDIR"])
                self.assertTrue(socket_folder.is_dir())
            self.assertTrue(socket_folder.is_dir(), socket_folder)
            self.assertEqual(Path(environment["XDG_CONFIG_HOME"]).parent, socket_folder)
            chrome.navigate("data:text/html,<title>Next fixture</title>")
            result = chrome.command("Runtime.evaluate", {"expression": "document.title", "returnByValue": True},
                                    chrome.session)
            self.assertEqual(cast(dict[str, object], result["result"])["value"], "Next fixture")
        self.assertFalse(socket_folder.exists())


if __name__ == "__main__":
    _ = unittest.main()
