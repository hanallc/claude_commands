"""Open console pages in isolated Chrome contexts."""
from __future__ import annotations

import base64
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import time
from typing import BinaryIO, cast, override

from scripts.lib import conf
from scripts.lib.process_group import STOP_WAIT_SECONDS
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.socket_test_support import BROWSER_PREFIX, ShortSocketDirectory, browser_socket_variables
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class PartAbsent(ValueError):
    """The selector has no visible box."""


# A shared browser outlives the test that starts it. A test can patch these folders into os.environ and remove them
# at its end, while the browser still writes there. So the browser takes the values that the process had at import.
PROCESS_BROWSER_FOLDERS: Mapping[str, str | None] = {name: os.environ.get(name) for name in ("XDG_CACHE_HOME", "XDG_STATE_HOME")}


def shared_browser_environment() -> dict[str, str]:
    """Return the current environment with the browser folders of the process, not of the running test."""
    environment = {name: value for name, value in os.environ.items() if name not in PROCESS_BROWSER_FOLDERS}
    return environment | {name: value for name, value in PROCESS_BROWSER_FOLDERS.items() if value is not None}


@dataclass(frozen=True)
class ParentFolder:
    """The parent removes this folder after the scope ends."""
    path: Path


class BrowserFolder:
    """The browser creates and removes its socket folder."""


class NoSocketFolder:
    """This browser needs no socket folder."""


BROWSER_FOLDER = BrowserFolder()
NO_SOCKET_FOLDER = NoSocketFolder()


def start_pipe_chrome(command: list[str], log: BinaryIO, environment: Mapping[str, str], *,
                      owner: BrowserFolder | ParentFolder = BROWSER_FOLDER
                      ) -> tuple[ManagedProcess[bytes], ShortSocketDirectory | ParentFolder]:
    """Start Chrome with a private folder that stays until the process stops."""
    if isinstance(owner, BrowserFolder):
        settings = conf.read(conf.repository_root() / "config" / "build_folders.conf")
        system_root = Path(settings.text("roots.system")).expanduser()
        sockets = ShortSocketDirectory(BROWSER_PREFIX, system_root=system_root)
        socket_folder = Path(sockets.name)
    else:
        sockets = owner
        private = owner.path
        socket_folder = private
        environment = {**environment, "HOME": str(private), "XDG_CACHE_HOME": str(private / "cache"),
                       "XDG_STATE_HOME": str(private / "state"), "XDG_DATA_HOME": str(private / "data"),
                       "XDG_RUNTIME_DIR": str(private)}
    try:
        process = launch(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, bufsize=0,
                         env={**environment, **browser_socket_variables(str(socket_folder)),
                              "XDG_CONFIG_HOME": str(socket_folder / "config"),
                              # A stalled session bus can block Chrome before it replies to DevTools.
                              "DBUS_SESSION_BUS_ADDRESS": f"unix:path={socket_folder / 'absent-bus'}"})
    except BaseException:
        if isinstance(sockets, ShortSocketDirectory):
            sockets.cleanup()
        raise
    return process, sockets


class Browser:
    def __init__(self, process: ManagedProcess[bytes],
                 sockets: ShortSocketDirectory | ParentFolder | NoSocketFolder = NO_SOCKET_FOLDER) -> None:
        self.process: ManagedProcess[bytes] = process
        self.closed: bool = False
        self.resources: ExitStack = ExitStack()
        self._sockets: ShortSocketDirectory | ParentFolder | NoSocketFolder = sockets

    def close(self) -> None:
        if self.closed:
            return
        try:
            self.resources.close()
        finally:
            try:
                self.process.stop(STOP_WAIT_SECONDS)
            except KeyboardInterrupt:
                self.process.close()
                self._finish_close()
                raise
            self._finish_close()

    def _finish_close(self) -> None:
        if isinstance(self._sockets, ShortSocketDirectory):
            self._sockets.cleanup()
        self.closed = True

    @contextmanager
    def stop_on_error(self) -> Generator[None]:
        try:
            yield
        except BaseException as error:
            try:
                self.close()
            except BaseException as cleanup_error:
                error.add_note(f"Browser cleanup failed: {cleanup_error}")
            raise


class PageChrome(Browser):
    """Keep one headless Chrome and open each page in a new browser context.

    A new Chrome for each page cost about 1 s of CPU to start.
    A new browser context keeps no cookies, storage or cache from an earlier page, as a new profile does.
    """

    def __init__(self, chrome: str, arguments: tuple[str, ...], *,
                 owner: BrowserFolder | ParentFolder = BROWSER_FOLDER) -> None:
        parent = owner.path if isinstance(owner, ParentFolder) else None
        self.root: Path = Path(tempfile.mkdtemp(prefix="page-chrome-", dir=parent))
        self.log: Path = self.root / "chrome.log"
        with self.log.open("wb") as log:
            # Chrome reads commands on fd 3 and writes replies on fd 4.
            process, sockets = start_pipe_chrome(
                ["sh", "-c", 'exec 3<&0 4>&1; exec "$@" 1>&2', "page-chrome", chrome, "--headless", "--no-sandbox",
                 "--disable-gpu", "--disable-dev-shm-usage", "--disable-background-networking", *arguments, "--remote-debugging-pipe",
                 f"--user-data-dir={self.root / 'profile'}", "about:blank"], log, shared_browser_environment(), owner=owner)
        super().__init__(process, sockets)
        self.pending: bytearray = bytearray()
        self.sequence: int = 0
        self.loaded: set[tuple[str, str]] = set()

    @override
    def close(self) -> None:
        super().close()
        shutil.rmtree(self.root, ignore_errors=True)

    def read(self, deadline: float) -> dict[str, object]:
        reader = self.process.stdout
        assert reader is not None
        while (end := self.pending.find(b"\0")) < 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([reader], [], [], remaining)[0]:
                raise TimeoutError("Chrome did not answer:\n" + self.log.read_text(errors="replace"))
            chunk = os.read(reader.fileno(), 65536)
            if not chunk:
                raise RuntimeError("Chrome stopped:\n" + self.log.read_text(errors="replace"))
            self.pending.extend(chunk)
        message = cast(dict[str, object], json.loads(self.pending[:end]))
        del self.pending[:end + 1]
        if message.get("method") == "Page.lifecycleEvent":
            event = cast(dict[str, str], message["params"])
            if event["name"] == "load":
                self.loaded.add((cast(str, message["sessionId"]), event["loaderId"]))
        return message

    def command(self, method: str, parameters: Mapping[str, object], deadline: float, session: str = "") -> dict[str, object]:
        self.sequence += 1
        request: dict[str, object] = {"id": self.sequence, "method": method, "params": parameters}
        if session:
            request["sessionId"] = session
        writer = self.process.stdin
        assert writer is not None
        data = memoryview(json.dumps(request).encode() + b"\0")
        while data:
            data = data[os.write(writer.fileno(), data):]
        while (reply := self.read(deadline)).get("id") != self.sequence:
            pass
        if "error" in reply:
            raise RuntimeError(f"{method}: {reply['error']}")
        return cast(dict[str, object], reply["result"])

    @contextmanager
    def page(self, destination: str, window_size: tuple[int, int] | None, deadline: float, *,
             clock: str = "") -> Generator[str]:
        """Open a page in a fresh context and wait for its load event."""
        context = cast(str, self.command("Target.createBrowserContext", {}, deadline)["browserContextId"])
        try:
            target = self.command("Target.createTarget", {"url": "about:blank", "browserContextId": context}, deadline)
            session = cast(str, self.command("Target.attachToTarget",
                                             {"targetId": target["targetId"], "flatten": True}, deadline)["sessionId"])
            for method, parameters in (("Page.enable", {}), ("Page.setLifecycleEventsEnabled", {"enabled": True}),
                                       ("Emulation.setFocusEmulationEnabled", {"enabled": True})):
                _ = self.command(method, parameters, deadline, session)
            if window_size is not None:
                width, height = window_size
                _ = self.command("Emulation.setDeviceMetricsOverride",
                                 {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
                                 deadline, session)
            if clock:
                _ = self.command("Emulation.setEmulatedMedia", {"features": [
                    {"name": "prefers-color-scheme", "value": "dark"},
                    {"name": "prefers-reduced-motion", "value": "reduce"}]}, deadline, session)
                _ = self.command("Page.addScriptToEvaluateOnNewDocument", {"source": clock}, deadline, session)
            navigation = self.command("Page.navigate", {"url": destination}, deadline, session)
            if "errorText" in navigation:
                raise RuntimeError(f"Page.navigate: {navigation['errorText']}")
            while (session, cast(str, navigation["loaderId"])) not in self.loaded:
                _ = self.read(deadline)
            yield session
        finally:
            _ = self.command("Target.disposeBrowserContext", {"browserContextId": context}, deadline)

    def evaluate(self, session: str, deadline: float, expression: str) -> object:
        reply = self.command("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                   "awaitPromise": True}, deadline, session)
        if "exceptionDetails" in reply:
            raise RuntimeError(str(reply["exceptionDetails"]))
        return cast(dict[str, object], reply["result"]).get("value")

    def dom(self, destination: str, window_size: tuple[int, int] | None) -> subprocess.CompletedProcess[str]:
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        with self.page(destination, window_size, deadline) as session:
            html = self.evaluate(session, deadline, "document.documentElement.outerHTML")
        return subprocess.CompletedProcess(destination, 0, str(html), "")

    def picture(self, destination: str, size: tuple[int, int], read_at: float, part: str,
                clicks: list[str], hover: str) -> bytes:
        """Draw the reading, apply the controls and capture the union of the visible boxes."""
        deadline = time.monotonic() + 60
        clock = f"""
const fixedTime = {round(read_at * 1000)};
performance.now = () => 0;
const RealDate = Date;
window.Date = new Proxy(RealDate, {{
  construct(target, args) {{ return new target(...(args.length ? args : [fixedTime])); }},
  apply() {{ return new RealDate(fixedTime).toString(); }},
  get(target, key) {{ return key === 'now' ? () => fixedTime : target[key]; }}
}});
"""
        with self.page(destination, size, deadline, clock=clock) as session:
            def evaluate(code: str) -> object:
                return self.evaluate(session, deadline, code)

            _ = evaluate("""(async () => {
              const style = document.createElement('style');
              style.textContent = '* {transition:none!important;animation:none!important;scroll-behavior:auto!important}';
              document.head.append(style);
              if (typeof pageRefresh !== 'undefined') {
                await pageRefresh.refresh(true);
                if (typeof reportRequest !== 'undefined') await reportRequest;
                if (!latest) throw Error('The page did not draw its data');
                if (typeof reportVersion !== 'undefined' && reportVersion !== latest.report_version)
                  throw Error('The page did not draw the report');
                if (typeof queueAccess !== 'undefined' && queueAccess !== null) {
                  while (!queueAccess?.token) await new Promise(requestAnimationFrame);
                }
                if (typeof refreshKill === 'function') await refreshKill();
              }
              await document.fonts.ready;
            })()""")
            for selector in clicks:
                if not evaluate(f"""(async () => {{
                    const control = document.querySelector({json.dumps(selector)});
                    if (!control) return false;
                    control.click();
                    do {{
                      await new Promise(requestAnimationFrame);
                    }} while (typeof scheduledSelection !== 'undefined' && scheduledSelection?.request);
                    if (document.getElementById('scheduled-log-count')?.textContent.includes('unavailable'))
                      throw Error('Scheduled run logs are unavailable');
                    return true;
                }})()"""):
                    raise PartAbsent(selector)
            if hover:
                point = evaluate(f"""(() => {{
                    const node = document.querySelector({json.dumps(hover)});
                    if (!node) return null;
                    node.scrollIntoView({{block:'center', inline:'center'}});
                    const r = node.getBoundingClientRect();
                    return {{x:r.x+r.width/2, y:r.y+r.height/2}};
                }})()""")
                if point is None:
                    raise PartAbsent(hover)
                _ = self.command("Input.dispatchMouseEvent", {"type": "mouseMoved", **cast(dict[str, float], point)},
                                 deadline, session)
            box = evaluate("""(async (part, hover) => {
                const frame = () => new Promise(requestAnimationFrame);
                await document.fonts.ready;
                await frame();
                await frame();
                const visible = selector => [...document.querySelectorAll(selector)]
                  .filter(e => e.checkVisibility({opacityProperty:true,visibilityProperty:true}))
                  .map(e => e.getBoundingClientRect()).filter(r => r.width && r.height);
                const boxes = visible(part);
                if (!boxes.length) return null;
                if (hover) {
                  const end = (await frame()) + 3000;
                  const tips = () => visible('#tip.on, #kill-tip:not([hidden]), [role="tooltip"]:not(#tip)');
                  while (!tips().length && (await frame()) < end) continue;
                  if (!tips().length) throw Error('The tooltip did not open');
                  boxes.push(...tips());
                }
                const x = Math.max(0, Math.floor(scrollX + Math.min(...boxes.map(r => r.left))));
                const y = Math.max(0, Math.floor(scrollY + Math.min(...boxes.map(r => r.top))));
                const width = Math.ceil(scrollX + Math.max(...boxes.map(r => r.right))) - x;
                const height = Math.ceil(scrollY + Math.max(...boxes.map(r => r.bottom))) - y;
                return {x,y,width,height,scale:1};
            })(""" + json.dumps(part) + ", " + json.dumps(hover) + ")")
            if box is None:
                raise PartAbsent(part)
            result = self.command("Page.captureScreenshot", {"format": "png", "clip": box,
                                  "captureBeyondViewport": True}, deadline, session)
            return base64.b64decode(cast(str, result["data"]), validate=True)
