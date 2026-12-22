"""Browser test helpers that several console page tests share."""
from __future__ import annotations

import atexit
import base64
import json
import os
import re
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO, cast, override
from urllib.parse import urlsplit
from unittest.mock import patch

from scripts.lib import conf
from scripts.lib.process_group import STOP_WAIT_SECONDS
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.socket_test_support import (BROWSER_PREFIX, ShortSocketDirectory, browser_socket_variables)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import list_records, workflow
from scripts.review_links import console, page_frame


def start_pipe_chrome(command: list[str], log: BinaryIO, environment: Mapping[str, str]
                      ) -> tuple[ManagedProcess[bytes], ShortSocketDirectory]:
    """Start Chrome with a private folder that stays until the process stops."""
    # The browser can stay open after the current fixture removes its configuration and temporary folders.
    settings = conf.read(conf.repository_root() / "config" / "build_folders.conf")
    system_root = Path(settings.text("roots.system")).expanduser()
    sockets = ShortSocketDirectory(BROWSER_PREFIX, system_root=system_root)
    socket_folder = Path(sockets.name)
    try:
        process = launch(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, bufsize=0,
                         env={**environment, **browser_socket_variables(sockets.name),
                              "XDG_CONFIG_HOME": str(socket_folder / "config"),
                              # A stalled session bus can block Chrome before it replies to DevTools.
                              "DBUS_SESSION_BUS_ADDRESS": f"unix:path={socket_folder / 'absent-bus'}"})
    except BaseException:
        sockets.cleanup()
        raise
    return process, sockets


def pressure_text() -> str:
    """Return the machine's memory and CPU pressure lines, for a browser stall message."""
    lines: list[str] = []
    for kind in ("memory", "cpu"):
        try:
            text = Path(f"/proc/pressure/{kind}").read_text(encoding="utf-8")
        except OSError:
            lines.append(f"{kind} pressure unavailable")
            continue
        lines.extend(f"{kind} {line}" for line in text.splitlines())
    return "; ".join(lines)


def browser_stall_text(problem: str, method: str, waited: float, process_state: str) -> str:
    """Name what the browser was doing when it stopped answering, so a red names its trigger."""
    return f"{problem} (last command {method}, waited {waited:.1f} s, {process_state}; {pressure_text()})"


def chrome_stall_text(process: ManagedProcess[bytes], method: str, started: float) -> str:
    """Give the Chrome did not answer text for a pipe Chrome that stopped answering a command."""
    returncode = process.poll()
    state = f"Chrome pid {process.pid} alive" if returncode is None else f"Chrome pid {process.pid} exited {returncode}"
    return browser_stall_text("Chrome did not answer", method, time.monotonic() - started, state)


class Browser:
    def __init__(self, process: ManagedProcess[bytes], sockets: ShortSocketDirectory | None = None) -> None:
        self.process: ManagedProcess[bytes] = process
        self.closed: bool = False
        self.resources: ExitStack = ExitStack()
        self._sockets: ShortSocketDirectory | None = sockets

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
        if self._sockets is not None:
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


class _ChromeCommandError(RuntimeError):
    def __init__(self, method: str, error: dict[str, object]) -> None:
        super().__init__(f"{method}: {error}")
        self.error: dict[str, object] = error


class Chrome(Browser):
    """Share the Chrome process and isolate each test."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.pending: bytearray = bytearray()
        self.loaded: set[tuple[str, str]] = set()
        self.origins: set[str] = set()
        self.sequence: int = 0
        self.last_method: str = "none"
        self.last_started: float = time.monotonic()
        self.blank: bool = True
        self.session_storage_written: bool = False
        self.page_scripts: set[str] = set()
        with (root / "chrome.log").open("wb") as log:
            process, sockets = start_pipe_chrome(
                ["sh", "-c", 'exec 3<&0 4>&1; exec "$@" 1>&2', "chrome-fixture",
                 "google-chrome", "--headless", "--no-sandbox", "--disable-gpu",
                 # A Chrome stopped before it unlinks a shared memory file leaves that file. TMPDIR goes with the test.
                 "--disable-dev-shm-usage", "--disable-background-networking",
                 "--no-first-run", "--allow-file-access-from-files", "--remote-debugging-pipe",
                 f"--user-data-dir={root / 'chrome'}", "about:blank"], log, shared_browser_environment())
        super().__init__(process, sockets)
        with self.stop_on_error():
            writer = process.stdin
            assert writer is not None
            os.set_blocking(writer.fileno(), False)
            # The first answer also waits for the Chrome start, which a cold machine can hold past one command deadline.
            self.context: str = cast(str, self.command("Target.createBrowserContext", {},
                                                       timeout=TEST_HANG_GUARD_SECS)["browserContextId"])
            self.target: str
            self.session: str
            self.open_fixture_tab()
            # The fixture tab keeps Chrome open after the startup tab closes.
            for tab in self.tabs():
                if tab["targetId"] != self.target:
                    self.close_tab(tab["targetId"])

    def open_fixture_tab(self) -> None:
        target = self.command("Target.createTarget", {"url": "about:blank", "browserContextId": self.context})
        self.target = cast(str, target["targetId"])
        self.session = cast(str, self.command("Target.attachToTarget",
            {"targetId": self.target, "flatten": True})["sessionId"])
        _ = self.command("Page.enable", {}, self.session)
        _ = self.command("Page.setLifecycleEventsEnabled", {"enabled": True}, self.session)
        _ = self.command("DOMStorage.enable", {}, self.session)
        self.blank = True

    def tabs(self) -> list[dict[str, str]]:
        targets = cast(list[dict[str, str]], self.command("Target.getTargets", {})["targetInfos"])
        return [target for target in targets if target["type"] == "page"]

    def close_tab(self, target: str) -> None:
        try:
            _ = self.command("Target.closeTarget", {"targetId": target})
        except _ChromeCommandError as error:
            if error.error.get("code") != -32602 or error.error.get("message") != "No target with given id found":
                raise

    def close_test_pages(self) -> None:
        if self.closed:
            return
        with self.stop_on_error():
            for opened in self.tabs():
                if opened["targetId"] != self.target:
                    self.close_tab(opened["targetId"])
            if not self.blank:
                self.navigate("about:blank")
            if self.session_storage_written or self.page_scripts:
                # The new tab has no session storage or page scripts.
                old_target = self.target
                self.open_fixture_tab()
                self.close_tab(old_target)
            _ = self.command("Page.resetNavigationHistory", {}, self.session)
            _ = self.command("Emulation.clearDeviceMetricsOverride", {}, self.session)
            _ = self.command("Emulation.setEmulatedMedia", {"media": "", "features": []}, self.session)
            _ = self.command("Network.clearBrowserCookies", {}, self.session)
            _ = self.command("Network.clearBrowserCache", {}, self.session)
            for origin in sorted(self.origins):
                _ = self.command("Storage.clearDataForOrigin",
                                 {"origin": origin, "storageTypes": "all"}, self.session)
            self.origins.clear()
            self.loaded.clear()
            self.session_storage_written = False
            self.page_scripts.clear()

    def stall_text(self) -> str:
        message = chrome_stall_text(self.process, self.last_method, self.last_started)
        try:
            with (self.root / "chrome.log").open("rb") as log:
                size = log.seek(0, os.SEEK_END)
                _ = log.seek(max(0, size - 8192))
                stderr = log.read(8192).decode(errors="replace").rstrip()
        except OSError as error:
            stderr = str(error)
        return message + "\nChrome stderr:\n" + (stderr or "(empty)")

    def read(self, deadline: float) -> dict[str, object]:
        reader = self.process.stdout
        assert reader is not None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(self.stall_text())
            end = self.pending.find(b"\0")
            if end >= 0:
                reply = cast(dict[str, object], json.loads(self.pending[:end]))
                del self.pending[:end + 1]
                method = reply.get("method")
                if method == "Page.lifecycleEvent":
                    lifecycle = cast(dict[str, str], reply["params"])
                    if lifecycle["name"] == "DOMContentLoaded":
                        self.loaded.add((cast(str, reply["sessionId"]), lifecycle["loaderId"]))
                elif method == "Page.frameNavigated":
                    navigation = cast(dict[str, dict[str, str]], reply["params"])
                    origin = navigation["frame"]["securityOrigin"]
                    if urlsplit(origin).scheme in {"http", "https", "file"}:
                        self.origins.add(origin)
                elif method in {"DOMStorage.domStorageItemAdded", "DOMStorage.domStorageItemUpdated"}:
                    storage = cast(dict[str, dict[str, bool]], reply["params"])
                    if not storage["storageId"]["isLocalStorage"]:
                        self.session_storage_written = True
                if time.monotonic() >= deadline:
                    raise TimeoutError(self.stall_text())
                return reply
            if not select.select([reader], [], [], remaining)[0]:
                raise TimeoutError(self.stall_text())
            chunk = os.read(reader.fileno(), 65536)
            if not chunk:
                raise RuntimeError((self.root / "chrome.log").read_text(errors="replace"))
            self.pending.extend(chunk)

    def command(self, method: str, parameters: dict[str, object], session: str = "", *,
                timeout: float = 20) -> dict[str, object]:
        self.sequence += 1
        self.last_method, self.last_started = method, time.monotonic()
        request: dict[str, object] = {"id": self.sequence, "method": method, "params": parameters}
        if session:
            request["sessionId"] = session
        writer = self.process.stdin
        assert writer is not None
        data = memoryview(json.dumps(request).encode() + b"\0")
        deadline = time.monotonic() + timeout
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [writer], [], remaining)[1] or time.monotonic() >= deadline:
                raise TimeoutError(f"Chrome did not accept the command. {self.stall_text()}")
            try:
                written = os.write(writer.fileno(), data)
            except BlockingIOError:
                continue
            data = data[written:]
        while True:
            reply = self.read(deadline)
            if reply.get("id") == self.sequence:
                if "error" in reply:
                    raise _ChromeCommandError(method, cast(dict[str, object], reply["error"]))
                result = cast(dict[str, object], reply["result"])
                if method == "Page.addScriptToEvaluateOnNewDocument" and session == self.session:
                    self.page_scripts.add(cast(str, result["identifier"]))
                elif method == "Page.removeScriptToEvaluateOnNewDocument" and session == self.session:
                    self.page_scripts.discard(cast(str, parameters["identifier"]))
                return result

    def navigate(self, destination: str) -> None:
        self.blank = False
        self.loaded.clear()
        navigation = self.command("Page.navigate", {"url": destination}, self.session)
        if "errorText" in navigation:
            raise RuntimeError(f"Page.navigate: {navigation['errorText']}")
        load = (self.session, cast(str, navigation["loaderId"]))
        deadline = time.monotonic() + 20
        while load not in self.loaded:
            _ = self.read(deadline)
        self.blank = destination == "about:blank"

    def dom(self, page: Path | str, marker: str, *, reduced_motion: bool,
            window_size: tuple[int, int] | None, keep_storage: bool = False) -> subprocess.CompletedProcess[str]:
        """Return the marker element’s outer HTML in stdout."""
        with self.stop_on_error():
            session = self.session
            if window_size is not None:
                width, height = window_size
                _ = self.command("Emulation.setDeviceMetricsOverride",
                    {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False}, session)
            else:
                _ = self.command("Emulation.clearDeviceMetricsOverride", {}, session)
            features = [{"name": "prefers-reduced-motion", "value": "reduce"}] if reduced_motion else []
            _ = self.command("Emulation.setEmulatedMedia", {"features": features}, session)
            destination = page.as_uri() if isinstance(page, Path) else page
            # Evaluate the promise in the new document, after the navigation.
            marker_literal = json.dumps(marker)
            clear_storage = "" if keep_storage else (
                "try { sessionStorage.clear(); localStorage.clear(); }"
                "catch (error) { if (error.name !== 'SecurityError') throw error; }"
            )
            script = clear_storage + (
                "globalThis.fixtureDOM = new Promise(resolve => {"
                "const observer = new MutationObserver(() => {"
                f"const result = document.getElementById({marker_literal});"
                "if (result) { observer.disconnect(); resolve(result.outerHTML); }"
                "});"
                "observer.observe(document, {childList: true, subtree: true});"
                "});"
            )
            hook = self.command("Page.addScriptToEvaluateOnNewDocument", {"source": script}, session)
            self.navigate(destination)
            try:
                response = self.command("Runtime.evaluate",
                    {"expression": "globalThis.fixtureDOM", "awaitPromise": True, "returnByValue": True}, session,
                    timeout=TEST_HANG_GUARD_SECS)
            except TimeoutError as error:
                raise TimeoutError(f"Chrome did not find {marker} in {destination}") from error
            result = cast(dict[str, object], response["result"])
            _ = self.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": hook["identifier"]}, session)
            self.navigate("about:blank")
            return subprocess.CompletedProcess(destination, 0, str(result.get("value", "")), "")


def firefox_test_environment(profile: Path, environment: Mapping[str, str]) -> dict[str, str]:
    """Keep the Firefox startup lock inside this browser's profile."""
    temporary = profile / "tmp"
    temporary.mkdir()
    return {**environment, "TMPDIR": str(temporary)}


def firefox_start_failure(process: ManagedProcess[bytes], log: str) -> str:
    status = process.poll()
    state = "still running" if status is None else f"exited with status {status}"
    return f"Firefox did not report a Marionette port (pid {process.pid}, {state}).\n{log}"


def marionette_port(root: Path, process: ManagedProcess[bytes], deadline: float) -> int:
    """Wait for Firefox to write its Marionette port in the profile under root, and return the port.

    Firefox opens MarionetteActivePort with O_TRUNC and then writes the port in one write call.
    A read between the two calls gets an empty file, so the wait is for the port text, not for the file.
    """
    port_file = root / "firefox" / "MarionetteActivePort"
    while not (text := port_file.read_text() if port_file.exists() else ""):
        if process.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(firefox_start_failure(process, (root / "firefox.log").read_text(errors="replace")))
        time.sleep(0.02)
    return int(text)


class Firefox(Browser):
    """Keep Firefox open and control its private profile through Marionette."""

    def __init__(self, root: Path, *, timeout: float | None = None) -> None:
        profile = root / "firefox"
        profile.mkdir()
        _ = (profile / "user.js").write_text(
            FIREFOX_TEST_PREFS + 'user_pref("browser.sessionhistory.max_total_viewers", 0);\n')
        with (root / "firefox.log").open("wb") as log:
            process = launch(
                ["firefox", "--headless", "--no-remote", "--profile", str(profile),
                 "--marionette", "--remote-allow-system-access", "about:blank"],
                stdout=log, stderr=log, env=firefox_test_environment(profile, os.environ))
        super().__init__(process)
        with self.stop_on_error():
            startup_timeout = TEST_HANG_GUARD_SECS if timeout is None else timeout
            deadline = time.monotonic() + startup_timeout
            address = ("127.0.0.1", marionette_port(root, process, deadline))
            self.connection: socket.socket = self.resources.enter_context(
                socket.create_connection(address, timeout=startup_timeout))
            self.stream: BinaryIO = self.resources.enter_context(self.connection.makefile("rb"))
            _ = self.read()
            self.sequence: int = 0
            capabilities: dict[str, object] = {"pageLoadStrategy": "none"}
            if timeout is not None:
                capabilities["timeouts"] = {"script": int(timeout * 1000)}
            _ = self.command("WebDriver:NewSession", {"capabilities": {"alwaysMatch": capabilities}})
            initial = cast(dict[str, str], self.command("WebDriver:GetWindowHandle"))
            self.initial: str = initial["value"]
            self.connection.settimeout(45 if timeout is None else timeout)

    def read(self) -> object:
        size = bytearray()
        while (byte := self.stream.read(1)) != b":":
            if not byte or not byte.isdigit():
                raise RuntimeError("Firefox closed the Marionette connection")
            size.extend(byte)
        return cast(object, json.loads(self.stream.read(int(size))))

    def command(self, method: str, parameters: dict[str, object] | None = None) -> object:
        self.sequence += 1
        message = json.dumps([0, self.sequence, method, parameters or {}]).encode()
        self.connection.sendall(str(len(message)).encode() + b":" + message)
        kind, sequence, error, result = cast(list[object], self.read())
        if kind != 1 or sequence != self.sequence or error is not None:
            raise RuntimeError(f"{method}: {error}")
        return result

    def script(self, source: str, arguments: list[object]) -> object:
        result = cast(dict[str, object], self.command("WebDriver:ExecuteScript", {"script": source, "args": arguments}))
        return result["value"]

    @contextmanager
    def page(self, destination: str, width: int, height: int, *, dark: bool = False,
             reduced_motion: bool = False) -> Generator[None]:
        with self.stop_on_error():
            _ = self.command("Marionette:SetContext", {"value": "chrome"})
            cleared = cast(dict[str, object], self.command("WebDriver:ExecuteAsyncScript", {
                "script": """
Services.prefs.setIntPref("ui.systemUsesDarkTheme", arguments[0]);
Services.prefs.setIntPref("ui.prefersReducedMotion", arguments[1]);
const flags = Ci.nsIClearDataService;
Services.clearData.deleteData(
    flags.CLEAR_COOKIES | flags.CLEAR_DOM_STORAGES | flags.CLEAR_ALL_CACHES | flags.CLEAR_HISTORY,
    arguments[2]);
""", "args": [int(dark), int(reduced_motion)],
            }))
            if cleared["value"] != 0:
                raise RuntimeError(f"Firefox could not clear profile data: {cleared['value']}")
            _ = self.command("Marionette:SetContext", {"value": "content"})
            window = cast(dict[str, str], self.command("WebDriver:NewWindow", {"type": "tab", "focus": True}))
            # If the switch fails, close the group to close the new tab.
            _ = self.command("WebDriver:SwitchToWindow", {"handle": window["handle"]})
            dimensions = cast(list[int], self.script("return [outerWidth - innerWidth, outerHeight - innerHeight];", []))
            _ = self.command("WebDriver:SetWindowRect", {"width": width + dimensions[0], "height": height + dimensions[1]})
            _ = self.command("WebDriver:Navigate", {"url": destination})
            yield
            _ = self.command("WebDriver:CloseWindow")
            _ = self.command("WebDriver:SwitchToWindow", {"handle": self.initial})

    def screenshot(self, path: Path) -> None:
        result = cast(dict[str, str], self.command("WebDriver:TakeScreenshot", {"full": False}))
        _ = path.write_bytes(base64.b64decode(result["value"]))

    def wait_for_load(self, destination: str) -> None:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if self.script("""
// The console can change the query with history.replaceState.
const navigation = performance.getEntriesByType('navigation')[0];
return navigation?.name.split('#', 1)[0] === arguments[0] && document.readyState === 'complete';
""", [destination.partition("#")[0]]) is True:
                return
            time.sleep(0.02)
        raise TimeoutError(f"Firefox did not load {destination}")


NO_DATA_FILE: dict[str, object] = {}
# A shared browser outlives the test that starts it. A test can patch these folders into os.environ and remove them
# at its end, while the browser still writes there. So the browser takes the values that the process had at import.
PROCESS_BROWSER_FOLDERS: Mapping[str, str | None] = {name: os.environ.get(name) for name in ("XDG_CACHE_HOME", "XDG_STATE_HOME")}
# Headless Firefox cannot make a window narrower than this; a narrower page narrows its tab in the shared Firefox.
FIREFOX_MIN_SHARED_WIDTH = 500
FIREFOX_DEFAULT_SIZE = (1366, 768)
# Each tab of a site-isolated Firefox starts its own content process, and a spare process starts after it.
# All test pages come from 127.0.0.1, so one content process serves every tab of a test Firefox.
# These preferences stop updates, telemetry, Safe Browsing, add-on services and network checks.
# Firefox keeps extensions and privileged pages in processes that already run.
FIREFOX_TEST_PREFS = ('user_pref("marionette.port", 0);\n'
                      'user_pref("fission.autostart", false);\n'
                      'user_pref("dom.ipc.processCount", 1);\n'
                      'user_pref("dom.ipc.processPrelaunch.enabled", false);\n'
                      'user_pref("toolkit.telemetry.enabled", false);\n'
                      'user_pref("toolkit.telemetry.unified", false);\n'
                      'user_pref("datareporting.policy.dataSubmissionEnabled", false);\n'
                      'user_pref("datareporting.healthreport.uploadEnabled", false);\n'
                      'user_pref("app.update.auto", false);\n'
                      'user_pref("app.update.checkInstallTime", false);\n'
                      'user_pref("app.normandy.enabled", false);\n'
                      'user_pref("browser.safebrowsing.malware.enabled", false);\n'
                      'user_pref("browser.safebrowsing.phishing.enabled", false);\n'
                      'user_pref("browser.safebrowsing.downloads.enabled", false);\n'
                      'user_pref("browser.safebrowsing.blockedURIs.enabled", false);\n'
                      'user_pref("extensions.update.enabled", false);\n'
                      'user_pref("extensions.getAddons.cache.enabled", false);\n'
                      'user_pref("extensions.blocklist.enabled", false);\n'
                      'user_pref("extensions.webextensions.remote", false);\n'
                      'user_pref("browser.tabs.remote.separatePrivilegedContentProcess", false);\n'
                      'user_pref("browser.newtabpage.enabled", false);\n'
                      'user_pref("browser.startup.page", 0);\n'
                      'user_pref("network.captive-portal-service.enabled", false);\n'
                      'user_pref("network.connectivity-service.enabled", false);\n'
                      'user_pref("browser.shell.checkDefaultBrowser", false);\n'
                      'user_pref("browser.search.update", false);\n'
                      'user_pref("browser.discovery.enabled", false);\n'
                      'user_pref("media.gmp-manager.updateEnabled", false);\n'
                      'user_pref("browser.sessionstore.resume_from_crash", false);\n'
                      'user_pref("geo.provider.network.url", "");\n'
                      'user_pref("browser.region.network.url", "");\n')


def private_firefox_command(profile: Path, width: int, height: int, *, dark: bool) -> tuple[list[str], dict[str, str]]:
    profile.mkdir()
    if dark:
        _ = (profile / "user.js").write_text('user_pref("ui.systemUsesDarkTheme", 1);\n')
    command = ["firefox", "--headless", "--no-remote", "--profile", str(profile), "--window-size", f"{width},{height}"]
    return command, {**os.environ, "MOZ_HEADLESS_WIDTH": str(width), "MOZ_HEADLESS_HEIGHT": str(height)}




def shared_browser_environment() -> dict[str, str]:
    """Return the current environment with the browser folders of the process, not of the running test."""
    environment = {name: value for name, value in os.environ.items() if name not in PROCESS_BROWSER_FOLDERS}
    return environment | {name: value for name, value in PROCESS_BROWSER_FOLDERS.items() if value is not None}


class MarionetteFirefox(Browser):
    """Keep Firefox open and control its private profile through Marionette."""

    def __init__(self, root: Path) -> None:
        profile = root / "firefox"
        profile.mkdir()
        _ = (profile / "user.js").write_text(
            FIREFOX_TEST_PREFS + 'user_pref("browser.sessionhistory.max_total_viewers", 0);\n')
        self.log: Path = root / "firefox.log"
        with self.log.open("wb") as log:
            process = launch(
                ["firefox", "--headless", "--no-remote", "--profile", str(profile),
                 "--marionette", "--remote-allow-system-access", "about:blank"],
                stdout=log, stderr=log, env=firefox_test_environment(profile, shared_browser_environment()))
        super().__init__(process)
        with self.stop_on_error():
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            address = ("127.0.0.1", marionette_port(root, process, deadline))
            self.connection: socket.socket = self.resources.enter_context(
                socket.create_connection(address, timeout=TEST_HANG_GUARD_SECS))
            self.stream: BinaryIO = self.resources.enter_context(self.connection.makefile("rb"))
            _ = self.read()
            self.sequence: int = 0
            _ = self.command("WebDriver:NewSession", {"capabilities": {"alwaysMatch": {"pageLoadStrategy": "none"}}})
            initial = cast(dict[str, str], self.command("WebDriver:GetWindowHandle"))
            self.initial: str = initial["value"]
            self.connection.settimeout(45)

    def read(self) -> object:
        size = bytearray()
        while (byte := self.stream.read(1)) != b":":
            if not byte or not byte.isdigit():
                raise RuntimeError("Firefox closed the Marionette connection")
            size.extend(byte)
        return cast(object, json.loads(self.stream.read(int(size))))

    def command(self, method: str, parameters: dict[str, object] | None = None) -> object:
        self.sequence += 1
        message = json.dumps([0, self.sequence, method, parameters or {}]).encode()
        self.connection.sendall(str(len(message)).encode() + b":" + message)
        kind, sequence, error, result = cast(list[object], self.read())
        if kind != 1 or sequence != self.sequence or error is not None:
            raise RuntimeError(f"{method}: {error}")
        return result

    def script(self, source: str, arguments: list[object]) -> object:
        result = cast(dict[str, object], self.command("WebDriver:ExecuteScript", {"script": source, "args": arguments}))
        return result["value"]

    @contextmanager
    def page(self, destination: str, width: int, height: int, *, dark: bool = False,
             reduced_motion: bool = False) -> Generator[None]:
        with self._page(destination, width, height, dark, reduced_motion, ""):
            yield

    @contextmanager
    def single_origin_page(self, destination: str, width: int, height: int, *, dark: bool = False,
                           reduced_motion: bool = False) -> Generator[None]:
        """Open a clean tab for a probe whose requests stay on one loopback origin."""
        url = urlsplit(destination)
        if url.scheme != "http" or url.hostname != "127.0.0.1" or url.port is None:
            raise ValueError(f"Expected a loopback probe with a port: {destination}")
        with self._page(destination, width, height, dark, reduced_motion, f"http://127.0.0.1:{url.port}"):
            yield

    @contextmanager
    def _page(self, destination: str, width: int, height: int, dark: bool, reduced_motion: bool,
              probe_origin: str) -> Generator[None]:
        with self.stop_on_error():
            _ = self.command("Marionette:SetContext", {"value": "chrome"})
            cleared = cast(dict[str, object], self.command("WebDriver:ExecuteAsyncScript", {
                "script": """
Services.prefs.setIntPref("ui.systemUsesDarkTheme", arguments[0]);
Services.prefs.setIntPref("ui.prefersReducedMotion", arguments[1]);
// A narrowed tab draws overlay scrollbars, as a narrow private window does, so a scrollbar takes no page width.
if (arguments[2]) Services.prefs.setIntPref("ui.useOverlayScrollbars", 1);
else Services.prefs.clearUserPref("ui.useOverlayScrollbars");
const flags = Ci.nsIClearDataService;
const data = flags.CLEAR_COOKIES | flags.CLEAR_DOM_STORAGES | flags.CLEAR_ALL_CACHES | flags.CLEAR_HISTORY;
const origin = arguments[3], done = arguments[4];
if (origin) {
    const principal = Services.scriptSecurityManager.createContentPrincipalFromOrigin(origin);
    Services.clearData.deleteDataFromPrincipal(principal, false, data, done);
} else {
    Services.clearData.deleteData(data, done);
}
""", "args": [int(dark), int(reduced_motion), int(width < FIREFOX_MIN_SHARED_WIDTH), probe_origin],
            }))
            if cleared["value"] != 0:
                raise RuntimeError(f"Firefox could not clear profile data: {cleared['value']}")
            _ = self.command("Marionette:SetContext", {"value": "content"})
            window = cast(dict[str, str], self.command("WebDriver:NewWindow", {"type": "tab", "focus": True}))
            # If the switch fails, close the group to close the new tab.
            _ = self.command("WebDriver:SwitchToWindow", {"handle": window["handle"]})
            dimensions = cast(list[int], self.script("return [outerWidth - innerWidth, outerHeight - innerHeight];", []))
            _ = self.command("WebDriver:SetWindowRect", {"width": max(width, FIREFOX_MIN_SHARED_WIDTH) + dimensions[0],
                                                         "height": height + dimensions[1]})
            # The tab's own browser stack sets the page width, also below the narrowest window.
            _ = self.command("Marionette:SetContext", {"value": "chrome"})
            _ = self.script("gBrowser.selectedBrowser.parentElement.style.maxWidth = arguments[0] + 'px';", [width])
            _ = self.command("Marionette:SetContext", {"value": "content"})
            # A resize settles after the call returns; the page loads only at its final size.
            deadline = time.monotonic() + 10
            while self.script("return [innerWidth, innerHeight];", []) != [width, height]:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Firefox did not size the tab to {width}x{height}")
                time.sleep(0.01)
            _ = self.command("WebDriver:Navigate", {"url": destination})
            yield
            _ = self.command("WebDriver:CloseWindow")
            _ = self.command("WebDriver:SwitchToWindow", {"handle": self.initial})

    def screenshot(self, path: Path) -> None:
        result = cast(dict[str, str], self.command("WebDriver:TakeScreenshot", {"full": False}))
        _ = path.write_bytes(base64.b64decode(result["value"]))

    def wait_for_load(self, destination: str) -> None:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if self.script("""
// The console can change the query with history.replaceState.
const navigation = performance.getEntriesByType('navigation')[0];
return navigation?.name.split('#', 1)[0] === arguments[0] && document.readyState === 'complete';
""", [destination.partition("#")[0]]) is True:
                return
            time.sleep(0.02)
        raise TimeoutError(f"Firefox did not load {destination}")


class _SharedFirefox:
    """Hold the one Firefox that the browser checks of this test process share."""

    browser: MarionetteFirefox | None = None


def _close_shared_firefox(browser: MarionetteFirefox, root: Path) -> None:
    browser.close()
    shutil.rmtree(root, ignore_errors=True)


def shared_firefox() -> MarionetteFirefox:
    """Return the shared Firefox; start it on first use and again after a failure closed it."""
    browser = _SharedFirefox.browser
    if browser is not None and not browser.closed and browser.process.poll() is None:
        return browser
    if browser is not None:
        browser.close()
    root = Path(tempfile.mkdtemp(prefix="review-links-firefox-"))
    browser = MarionetteFirefox(root)
    _ = atexit.register(_close_shared_firefox, browser, root)
    _SharedFirefox.browser = browser
    return browser


class PageChrome(Browser):
    """Keep one headless Chrome and open each page in a new browser context.

    A new Chrome for each page cost about 1 s of CPU to start.
    A new browser context keeps no cookies, storage or cache from an earlier page, as a new profile does.
    """

    def __init__(self, chrome: str, arguments: tuple[str, ...]) -> None:
        self.root: Path = Path(tempfile.mkdtemp(prefix="page-chrome-"))
        self.log: Path = self.root / "chrome.log"
        with self.log.open("wb") as log:
            # Chrome reads commands on fd 3 and writes replies on fd 4.
            process, sockets = start_pipe_chrome(
                ["sh", "-c", 'exec 3<&0 4>&1; exec "$@" 1>&2', "page-chrome", chrome, "--headless", "--no-sandbox",
                 "--disable-gpu", "--disable-dev-shm-usage", "--disable-background-networking", *arguments, "--remote-debugging-pipe",
                 f"--user-data-dir={self.root / 'profile'}", "about:blank"], log, shared_browser_environment())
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

    def dom(self, destination: str, window_size: tuple[int, int] | None) -> subprocess.CompletedProcess[str]:
        """Load the page as `chrome --dump-dom` does and return the DOM after the load event."""
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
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
            navigation = self.command("Page.navigate", {"url": destination}, deadline, session)
            if "errorText" in navigation:
                raise RuntimeError(f"Page.navigate: {navigation['errorText']}")
            while (session, cast(str, navigation["loaderId"])) not in self.loaded:
                _ = self.read(deadline)
            result = self.command("Runtime.evaluate", {"expression": "document.documentElement.outerHTML",
                                                       "returnByValue": True}, deadline, session)
        finally:
            _ = self.command("Target.disposeBrowserContext", {"browserContextId": context}, deadline)
        return subprocess.CompletedProcess(destination, 0, cast(str, cast(dict[str, object], result["result"])["value"]), "")


class _SharedPageChrome:
    """Hold the Chromes that the page checks of this test module share, one for each command line."""

    browsers: dict[tuple[str, ...], PageChrome] = {}


def chrome_page_dom(chrome: str, destination: str, window_size: tuple[int, int] | None = None, *,
                    arguments: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    """Load one page in the module's Chrome for these arguments; start it on first use and again after it stopped."""
    key = (chrome, *arguments)
    browser = _SharedPageChrome.browsers.get(key)
    if browser is not None and (browser.closed or browser.process.poll() is not None):
        browser.close()
        browser = None
    if browser is None:
        browser = PageChrome(chrome, arguments)
        unittest.addModuleCleanup(_close_page_chrome, key, browser)
        _SharedPageChrome.browsers[key] = browser
    return browser.dom(destination, window_size)


def _close_page_chrome(key: tuple[str, ...], browser: PageChrome) -> None:
    browser.close()
    if _SharedPageChrome.browsers.get(key) is browser:
        del _SharedPageChrome.browsers[key]


class _SharedChrome:
    """Hold the fixture Chrome that the browser tests of this test module share."""

    browser: Chrome | None = None


def shared_chrome(case: unittest.TestCase) -> Chrome:
    """Return the module's fixture Chrome; start it on first use and again after it stopped.

    A Chrome start costs about 1 s of CPU. The cleanup of each test closes the extra tabs and clears cookies, cache,
    storage and emulation, so a test sees no state of an earlier test.
    """
    browser = _SharedChrome.browser
    if browser is not None and (browser.closed or browser.process.poll() is not None):
        browser.close()
        browser = None
    if browser is None:
        root = Path(tempfile.mkdtemp(prefix="fixture-chrome-"))
        try:
            browser = Chrome(root)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
        unittest.addModuleCleanup(_close_shared_chrome, browser)
        _SharedChrome.browser = browser
    case.addCleanup(browser.close_test_pages)
    return browser


def _close_shared_chrome(browser: Chrome) -> None:
    browser.close()
    shutil.rmtree(browser.root, ignore_errors=True)
    if _SharedChrome.browser is browser:
        _SharedChrome.browser = None


def firefox_until_complete(destination: str, complete: threading.Event, *,
                           window_size: tuple[int, int] = FIREFOX_DEFAULT_SIZE, dark: bool = False,
                           timeout: float = 45) -> bool:
    """Show the page in a clean tab of the shared Firefox until its probe sets complete; return whether it did.

    Each page gets cleared cookies, storage, caches and history, so a page sees no state of an earlier page.
    """
    width, height = window_size
    browser = shared_firefox()
    with browser.page(destination, width, height, dark=dark):
        return complete.wait(timeout)


UNTIL_SCRIPT = r"""
 const until=async(test,label)=>{
  const end=performance.now()+8000;
  while(!test()){
   if(performance.now()>end) throw new Error(label);
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
 };
"""

UNDO_ACTION_SCRIPT = r"""
function fixtureUndo(){
 const realFetch=window.fetch.bind(window),posts=[];
 window.fetch=async(url,options={})=>{
  if(options.method!=='POST') return realFetch(url,options);
  if(String(url).endsWith('/confirm')) return Response.json({});
  if(String(url).endsWith('/undo')) return Response.json({outcome:'undone'});
  if(new Headers(options.headers).get('X-Undo-Hold')!=='1') throw new Error('The action sent no hold header.');
  posts.push(new URLSearchParams(options.body));
  return Response.json({hold:'a'.repeat(24),seconds:30},{status:202,headers:{'X-Send-Hold':'held'}});
 };
""" + UNTIL_SCRIPT + r"""
 const toast=()=>window.top.document.querySelector('[data-send-undo]');
 async function undo(expected='Saved.'){
  await until(()=>toast()?.querySelector('button'),'The Undo toast did not show.');
  const current=toast();
  const button=current.querySelector('button');
  if(current.querySelector('span').textContent!==expected || button.textContent!=='Undo')
   throw new Error('The toast must say '+expected+' and offer Undo.');
  button.click();
  await until(()=>!current.isConnected,'The Undo toast did not close.');
 }
 return {realFetch,posts,until,undo};
}
"""

def source_retry_results(markup: str) -> list[list[str]]:
    probe = '<script>' + UNDO_ACTION_SCRIPT + r"""
(async()=>{
 const {realFetch,until}=fixtureUndo(),failures=[];
 try{
  const button=document.querySelector('[data-retry-review-read]');
  const notice=document.querySelector('[data-review-source-notices]') || button.parentElement;
  let rejectRead;
  window.fetch=()=>new Promise((resolve,reject)=>{rejectRead=reject;});
  button.click();
  if(!notice.hidden) failures.push('Retry must hide the old failure at the press.');
  await until(()=>rejectRead,'Retry did not request the source.');
  rejectRead(new Error('Offline.'));
  await until(()=>!button.disabled,'Retry stayed disabled.');
  if(notice.hidden || !notice.textContent.includes('Source unavailable.') || button.hidden)
   failures.push('A failed read must restore the reason and Retry.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
    return firefox_probe_results(markup.replace('</body>', probe+'</body>').encode())


STATUS_PAGES = (
    ("accounts", "Accounts", "users", "Accounts", 45),
    ("alerts", "Alerts", "bell", "Alerts", 45),
    ("aws", "AWS", "cloud", "AWS", 3900),
    ("aws_machines", "AWS Machines", "server", "AWS Machines", 3900),
    ("builds", "Builds", "hammer", "Builds", 15),
    ("disks", "Disks", "hard-drive", "Disks", 600),
    ("images", "Mockups", "image", "Mockups", 45),
    ("list", "List", "list-checks", "The List", 45),
    ("review", "Review", "inbox", "Review", 45),
)


def write_workflow_fixture(folder: Path) -> None:
    """Write the fixed words. The tests expect them, and the saved word can have any value."""
    _ = write_config_fixture(folder / "workflow.conf", "".join(
        f"{section}.{member.name.lower()}.shown={workflow.FIXED.word(member)}\n"
        for section, members in (("states", list_records.ItemState), ("marks", list_records.ItemMark),
                                 ("types", list_records.ItemType)) for member in members))


@contextmanager
def status_configuration() -> Generator[None]:
    with tempfile.TemporaryDirectory(prefix="page-status-config-") as temporary:
        root = Path(temporary)
        pages = "".join(
            f"page.{name}.label={label}\npage.{name}.icon={icon}\npage.{name}.title={title}\n"
            + f"# range: 0.001..86400\nstatus.{name}.age_limit_seconds={age}\n"
            for name, label, icon, title, age in STATUS_PAGES
        )
        _ = (root / "console.conf").write_text(
            "# range: 0.001..86400\nstatus.round_trip_limit_seconds=1\n"
            + "# range: 0.001..86400\nstatus.render_limit_seconds=1\n"
            + "# range: 0.001..86400\nstatus.reading_delay_seconds=1\n"
            + pages)
        _ = write_config_fixture(root / "review_links.conf",
            "# range: 5..300\npage_refresh_seconds=15\n"
            + "# range: 0.5..60\nframe_retry_seconds=2\n"
            + "# whole: 1..300\npage_request_timeout_seconds=15\n")
        write_workflow_fixture(root)
        with patch.dict(os.environ, {"CONF_DIR": temporary, "USER_ZONE": "America/New_York"}):
            yield


PROBE_SAVE_NOTICE = {"save_fault": "Save failed at 08:00; sent to receiver", "alert_pending": False}
"""The notice that a probe page receives for a failed save report (List 587)."""


def firefox_probe_results(page: bytes, *, window_size: tuple[int, int] | None = None,
                          dark: bool = False, screenshot: Path | None = None,
                          post_page: Callable[[bytes], tuple[int, bytes]] | None = None) -> list[list[str]]:
    """Load the page in a headless Firefox frame and return the failure lists its probe posts."""
    results: list[list[str]] = []
    complete = threading.Event()

    class BrowserProbe(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if self.path == "/complete":
                _ = complete.wait(TEST_HANG_GUARD_SECS)
            elif self.path == "/":
                viewport = (b'<style>body{margin:0}iframe{display:block;border:0;width:100vw;height:100vh}</style>'
                            if screenshot is not None else b"")
                _ = self.wfile.write(viewport + b'<iframe src="/accounts"></iframe><img hidden src="/complete">')
            else:
                _ = self.wfile.write(page)

        def do_POST(self) -> None:
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == page_frame.PAGE_SAVE_REPORT_PATH:
                # A failed save sends its fault report here; the probe sees the receiver's notice.
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                _ = self.wfile.write(json.dumps(PROBE_SAVE_NOTICE).encode())
                return
            if self.path == "/accounts" and post_page is not None:
                status, body = post_page(payload)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                _ = self.wfile.write(body)
                return
            if not payload:
                # A page can send an empty keepalive POST on pagehide; it is not a probe result.
                self.send_response(204)
                self.end_headers()
                return
            results.append(cast(list[str], json.loads(payload)))
            complete.set()
            self.send_response(204)
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), BrowserProbe) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            destination = f"http://127.0.0.1:{server.server_port}/"
            width, height = window_size or FIREFOX_DEFAULT_SIZE
            browser = shared_firefox()
            with browser.page(destination, width, height, dark=dark):
                if not complete.wait(45):
                    raise AssertionError("Firefox did not post the probe result.")
                if screenshot is not None:
                    browser.screenshot(screenshot)
        finally:
            complete.set()
            server.shutdown()
            thread.join(TEST_HANG_GUARD_SECS)
    return results


def assert_status_states(case: unittest.TestCase, markup: str, period_seconds: float,
                         reading: dict[str, object] = NO_DATA_FILE, failed_markup: str = "", *,
                         run_probe: Callable[[type[BaseHTTPRequestHandler], threading.Event, str], None] | None = None
                         ) -> None:
    """Run the complete page with its loader and its configured request period."""
    setup = r'''<script>
const nativeFetch=fetch, nativeTimeout=setTimeout, intervals=new Map();
let timerId=0, wall=Date.now(), perf=0, statusVisibility='visible', mode='good', reads=0, measureFails=false, saveFails=false;
const pending=[], errors=[];
const original=MARKUP, savedReading=READING, expectedPeriod=PERIOD, failedPage=FAILED_PAGE;
const detailEnd=DETAIL_END, marked=original.endsWith(detailEnd);
if(original.includes('<title>Builds</title>')) mode='retained';
if(original.includes('<title>Disks</title>')) measureFails=true;
Date.now=()=>wall;
Object.defineProperty(performance,'now',{value:()=>perf});
Object.defineProperty(document,'visibilityState',{get:()=>statusVisibility});
window.setInterval=(run,ms)=>{intervals.set(++timerId,{run,ms});return timerId;};
window.clearInterval=key=>intervals.delete(key);
window.requestAnimationFrame=run=>nativeTimeout(()=>run(perf),0);
addEventListener('error',event=>errors.push(event.message));
addEventListener('unhandledrejection',event=>errors.push(String(event.reason)));
const payload=()=>({...savedReading,read_at:wall/1000,measured_at:wall/1000,render_seconds:.42});
function response(status=200){
 const doc=new DOMParser().parseFromString(mode==='cached' ? failedPage : original,'text/html');
 doc.querySelector('meta[data-studio-detail-complete]')?.remove();
 const facts=doc.querySelector('[data-page-status]');
 facts.dataset.readAt=wall/1000;facts.dataset.renderSeconds=.42;
 const root=doc.querySelector('[data-accounts],[data-review-content],[data-images],[data-investigations],[data-list],[data-review]');
 if(root) root.dataset.loaded='true';
 const aws=doc.querySelector('#aws-prices-data');
 if(aws) aws.textContent=JSON.stringify({...JSON.parse(aws.textContent),read_at:wall/1000,render_seconds:.42});
 const end=marked ? (mode==='cut' ? detailEnd.slice(0,-1) : detailEnd) : '';
 return {ok:status===200,status,text:async()=>doc.documentElement.outerHTML+end,json:async()=>payload(),
  headers:{get:()=>null}};
}
window.fetch=async(url,options={})=>{
 if(options.method==='HEAD') return response();
 if(String(url).includes('report.json')) return {ok:false,status:404};
 // The Disks page also reads the Builds data; the status checks count only the page's own reads.
 if(original.includes('<title>Disks</title>') && String(url).includes('memory.json')) return {ok:false,status:404};
 if(options.method==='POST' && String(url)!=='measure')
  return saveFails && !String(url).endsWith('/confirm') ? Response.json({reason:'Read refused.'},{status:400}) : Response.json({});
 if(String(url)==='measure') return {ok:!measureFails,status:measureFails ? 502 : 200,
  json:async()=>({state:'current',reason:measureFails ? 'HTTP 502' : ''})};
 reads++;
 if(mode==='pending') return new Promise(resolve=>pending.push(resolve));
 if(mode==='failed') return response(502);
 if(mode==='missing') return response(404);
 if(mode==='retained') return {...response(),json:async()=>({...payload(),read_error:'queue unavailable'})};
 if(mode==='invalid') return {...response(),text:async()=>
  (await response().text()).replace('data-render-seconds="0.42"','data-render-seconds="bad"')};
 return response();
};
</script>'''
    setup = (setup.replace('DETAIL_END', json.dumps(page_frame.STUDIO_DETAIL_END))
             .replace('MARKUP', json.dumps(markup).replace('</', '<\\/'))
             .replace('READING', json.dumps(reading).replace('</', '<\\/'))
             .replace('PERIOD', str(period_seconds * 1000))
             .replace('FAILED_PAGE', json.dumps(failed_markup).replace('</', '<\\/')))
    probe = r'''<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>nativeTimeout(resolve,0))));
 const line=document.querySelector('[data-page-status]');
 const part=name=>line.querySelector('[data-status-'+name+']');
 const age=()=>part('age').textContent;
 const state=()=>line.dataset.state;
 const measure=line.querySelector('#measure-now');
 const checkMeasure=()=>{
  if(document.title!=='Disks') return;
  const bar=line.getBoundingClientRect(),button=measure?.getBoundingClientRect();
  check(measure===line.querySelector('#measure-now') && measure?.checkVisibility() &&
   measure.innerText.trim()==='Measure now' && button && Math.abs(button.right-bar.right)<1 &&
   button.top>=bar.top && button.bottom<=bar.bottom,
   'the '+state()+' line shows the same labeled Measure now button at its right edge');
 };
 const checkMeasureFailure=()=>{
  const notice=document.querySelector('#measure-failure');
  check(state()==='Live' && !part('age').hidden && age()==='0 s ago' &&
   notice.checkVisibility() && notice.textContent==='HTTP 502',
   'a refused Disks measure shows its notice and keeps the live data time');
 };
 const shown=()=>dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 const requestTimer=()=>[...intervals.values()].find(timer=>timer.ms===expectedPeriod);
 const clock=()=>[...intervals.values()].find(timer=>timer.ms===1000);
 const read=async()=>{if(expectedPeriod){perf+=expectedPeriod+1;requestTimer().run();}else shown();await flush();};
 try{
  checkMeasure();
  if(document.readyState!=='complete') await new Promise(resolve=>addEventListener('load',resolve,{once:true}));
  await flush();
  if(mode==='retained'){
   check(state()==='Failed' && !part('age').hidden && age()==='0 s ago',
    'a first failed read with shown data keeps its data time');
   mode='good';
  }
  if(measureFails){
   checkMeasureFailure();
   measureFails=false;
  }
  shown();await flush();
  check(reads>0 && state()==='Live','the real loader completes a good read');
  checkMeasure();
  check(part('render').textContent==='render 0.42 s','the real loader supplies render time');
  check(!part('trip').hidden && /^round trip [\d.]+ s$/.test(part('trip').textContent),
   'the Live line shows round trip before render time');
  const positions=[...line.children].filter(node=>!node.hidden && !node.matches('[data-status-announcement]'));
  check(positions.length===4 && positions[0].matches('.page-status-state') && positions[1]===part('age') &&
   positions[2]===part('trip') && positions[3]===part('render'),'the Live line has the same four positions');
  const originalScroll=scrollY;
  scrollTo({top:0,behavior:'instant'});
  const title=document.querySelector('.page-title'),titleBox=title.getBoundingClientRect(),lineBox=line.getBoundingClientRect();
  const header=title.closest('.page-top');
  const headingBox=(title.closest('.page-heading') || title).getBoundingClientRect();
  const main=document.querySelector('main'),mainBox=main.getBoundingClientRect(),width=document.documentElement.clientWidth;
  // A wide page uses the pane width; a text page keeps the 1124 px column.
  check(mainBox.width===(main.classList.contains('page-wide')?width:Math.min(width,1124)) &&
   Math.abs(mainBox.left-(width-mainBox.right))<1,'the page uses the shared centered column');
  check(main.classList.contains('page-wide')===['Builds','Alerts'].includes(document.title),'Builds and Alerts use the pane width');
  check(titleBox.x===mainBox.x+32 && headingBox.y===32,'the title starts at the shared column edge');
  const searchField=main.querySelector('[data-review] #list-search');
  const search=searchField?.getBoundingClientRect();
  // The Studio view switch shares the status row at its right end (List 1103).
  const viewSwitch=main.querySelector('.page-top>[data-studio-view]')?.getBoundingClientRect();
  if(search){
   check(lineBox.x===titleBox.x && search.top===headingBox.bottom+8,'the status and search row follows the title');
   check(lineBox.right<=search.left && Math.abs((lineBox.top+lineBox.bottom)-(search.top+search.bottom))<2,
    'the live status and search share the row');
  }else if(viewSwitch?.width){
   check(lineBox.x===titleBox.x && viewSwitch.top===headingBox.bottom+8,'the status and view switch row follows the title');
   check(lineBox.right<=viewSwitch.left && Math.abs(viewSwitch.right-headingBox.right)<1
    && Math.abs((lineBox.top+lineBox.bottom)-(viewSwitch.top+viewSwitch.bottom))<2,
    'the live status and the view switch share the row, with the switch at its right end');
  }else{
   check(lineBox.x===titleBox.x && lineBox.y===headingBox.bottom+8,'the line follows the title row in the same column');
   check(lineBox.width===headingBox.width,'the line uses the full title row width');
  }
  check(getComputedStyle(title).fontSize==='26px' && getComputedStyle(title).fontWeight==='700',
   'the title uses the shared size and weight');
  check(getComputedStyle(line).fontSize==='14px' && getComputedStyle(line).lineHeight==='21px',
   'the line uses the shared font');
  const frozenNode=header.querySelector('[data-page-top-controls]'),frozen=frozenNode?.getBoundingClientRect();
  // The row above can hold more than the status, such as the Studio view switch (List 1103).
  const rowAbove=Math.max(lineBox.bottom,...[...header.children].filter(node=>node!==frozenNode && node.getClientRects().length
   && frozen && node.getBoundingClientRect().bottom<=frozen.top).map(node=>node.getBoundingClientRect().bottom));
  if(frozen) check(Math.abs(frozen.top-rowAbove-20)<1,'the frozen controls follow the row above them by 20 pixels');
  const lowerSpace=header.getBoundingClientRect().bottom-Math.max(lineBox.bottom,search?.bottom ?? 0,frozen?.bottom ?? 0)
   +parseFloat(getComputedStyle(header).marginBottom);
  check(Math.abs(lowerSpace-(search ? 12 : 20))<1,'the header keeps the expected space below its last row');
  const ink=document.createElement('span');ink.style.color='var(--ink)';line.append(ink);
  check(getComputedStyle(title).color===getComputedStyle(ink).color,'the title uses the shared ink color');ink.remove();
  check(getComputedStyle(document.body).backgroundColor===getComputedStyle(line).backgroundColor,
   'the line uses the page background without a separate band');
  const content=document.querySelector('[data-review-content],[data-investigations],[data-image-layout],[data-list],[data-review]');
  if(content) check(content.getBoundingClientRect().x===titleBox.x,'the page content starts at the title edge');
  const icon=line.querySelector('[data-status-icon=Live] svg').getBoundingClientRect();
  check(icon.width===16 && icon.height===16,'the Live icon uses the shared size');
  scrollTo({top:originalScroll,behavior:'instant'});
  const root=document.querySelector('[data-accounts],[data-review-content],[data-images],[data-investigations],[data-list],[data-review]');
  if(root) check(root.dataset.loaded==='true','the real loader replaces page content');
  if(expectedPeriod) check(!!requestTimer(),'the real request period runs');
  else check([...intervals.values()].every(timer=>timer.ms===1000),'the zero-period page has only its age timer');
  const checkReviewSticky=()=>{
   if(!searchField) return;
   const spacer=document.createElement('div');spacer.style.height='200vh';
   root.querySelector('.review-queue').append(spacer);
   const top=scrollY;
   scrollTo({top:innerHeight,behavior:'instant'});
   const frozenTop=header.getBoundingClientRect();
   const frozenTitle=title.getBoundingClientRect(), frozenLine=line.getBoundingClientRect();
   check(scrollY>0 && Math.abs(frozenTop.top)<1 && frozenTitle.top>=0 &&
    frozenLine.top>=frozenTitle.bottom && frozenLine.bottom<=innerHeight,
    'The title and '+state()+' status stay visible when the Review queue scrolls.');
   scrollTo({top,behavior:'instant'});spacer.remove();
  };
  const count=reads;
  wall+=(JSON.parse(line.dataset.statusOptions).ageLimit+65)*1000;clock().run();
  check(state()==='Late' && age().includes('min ago'),'the shown data becomes Late');
  checkReviewSticky();
  checkMeasure();
  check(reads===count,'the age clock does not read');
  if(marked && root && !root.matches('[data-review]')){
   mode='cut';await read();
   check(state()==='Failed' && root.isConnected,'a cut HTML read keeps the current page');
  }
  mode='failed';await read();
  check(state()==='Failed' && !part('age').hidden && part('reason').textContent==='HTTP 502',
   'a real failed read retains the shown data time');
  checkMeasure();
  checkReviewSticky();
  if(searchField){
   const originalWidth=frameElement.style.width,reason=part('reason'),originalReason=reason.textContent;
   frameElement.style.width='801px';
   reason.textContent='Could not read /fixtures/'+ 'unavailable-source-path'.repeat(20);
   const bounds=reason.getBoundingClientRect(),searchBox=searchField.getBoundingClientRect();
   check(innerWidth===801 && bounds.right<=searchBox.left,
    'A long error stays left of Search just above the layout breakpoint.');
   frameElement.style.width=originalWidth;reason.textContent=originalReason;
  }
  mode='good';await read();
  check(state()==='Live','a later real read recovers');
  if(document.querySelector('[data-review-content]')){
   const field=document.querySelector('textarea,input[type=text]');
   if(field){field.value='Keep this text.';field.dispatchEvent(new Event('input',{bubbles:true}));
    await read();check(state()==='Paused','a real review field holds the page');
    field.value='';field.dispatchEvent(new Event('input',{bubbles:true}));await flush();
    check(state()==='Live','clearing the review field applies its held page');}
  }
  if(expectedPeriod){
   mode='pending';await read();shown();await flush();
   check(pending.length===2,'a visible page supersedes the unresolved read');
   pending[1](response());await flush();
   const before=reads;await read();
   check(reads===before+1,'the next scheduled read ignores the superseded request');
   pending[2]?.(response());await flush();pending[0](response());await flush();mode='good';
  }
  const failedSaveForm=document.querySelector('[data-read-form]');
  if(failedSaveForm){
   mode='pending';saveFails=true;const first=pending.length;await read();
   failedSaveForm.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();
   check(failedSaveForm.querySelector('[data-save-status]').textContent==='Read refused.',
    'the failed investigation save retains its error');
   const before=reads;await read();
   check(reads===before+1,'a failed investigation save permits the next scheduled read while the older read remains pending');
   pending[first+1]?.(response());await flush();pending[first](response());await flush();
   mode='good';saveFails=false;
  }
  const readForm=document.querySelector('[data-read-form]');
  if(readForm){
   mode='pending';const first=pending.length;await read();
   readForm.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();
   check(pending.length===first+2,'a saved investigation supersedes its older read');
   pending[first+1](response());await flush();
   const before=reads;await read();
   check(reads===before+1,'a saved investigation permits a scheduled read while the older read remains pending');
   pending[first+2]?.(response());await flush();pending[first](response());await flush();mode='good';
  }
  if(root){
   mode='invalid';await read();
   check(state()==='Failed' && part('reason').textContent==='The data has no render time.',
    'a real HTML read rejects an invalid render time');
   mode='good';await read();
  }
  if(failedPage){
   mode='cached';await read();
   check(state()==='Failed' && !part('age').hidden && part('reason').textContent==='The Accounts render failed.',
    'a cached Accounts response reports its render failure');
   check(document.querySelector('[data-accounts]').textContent.includes('board'),
    'the Accounts board stays visible after a render failure');
   mode='good';await read();check(state()==='Live','a successful Accounts render clears failure');
  }
  if(document.title==='Builds'){
   mode='retained';await read();
   check(state()==='Failed' && !part('age').hidden && age()==='0 s ago',
    'a retained Builds reading has its data time after a queue failure');
   check(document.querySelector('#v-cap').textContent!=='unavailable','the retained Builds data remains visible');
  }
  if(document.title==='Disks'){
   check(document.querySelector('#drives .card')!==null,'the cached drive remains visible');
   mode='missing';const kept=document.querySelector('#drives').innerHTML;await read();
   check(state()==='Failed' && part('reason').textContent==='HTTP 404','a missing Disks file reports failure');
   check(document.querySelector('#drives').innerHTML===kept,'a missing Disks file keeps the shown drives');
   mode='good';measureFails=true;await read();
   checkMeasureFailure();
  }
  statusVisibility='hidden';document.dispatchEvent(new Event('visibilitychange'));await flush();
  check(state()==='Paused','a hidden page pauses');
  checkMeasure();
 }catch(error){failures.push(String(error));}
 failures.push(...errors);
 await nativeFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>'''
    page = markup.replace('<head>', '<head>' + setup, 1).replace('</body>', probe + '</body>').encode()
    match = re.search(r'<title>([^<]+)</title>', markup)
    assert match is not None
    identity = 'list' if match[1] == 'The List' else match[1].split()[0].lower()
    if identity in ('changes', 'questions', 'investigations'):
        identity = 'review'
    with status_configuration():
        settings = conf.read("console").values()
        pages = tuple(console.ConsolePage(name, settings[f"page.{name}.label"], settings[f"page.{name}.icon"],
                                         settings[f"page.{name}.title"], console.AvailablePage('/page'))
                      for name, *_ in STATUS_PAGES)
        shell = console.render(pages, console.UnavailablePage()).replace(b'</body>', b'<img hidden src="/complete"></body>')
    results: list[list[str]] = []
    complete = threading.Event()

    class BrowserProbe(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            if self.path == '/complete':
                _ = complete.wait(TEST_HANG_GUARD_SECS)
            elif self.path.startswith('/?page='):
                _ = self.wfile.write(shell)
            else:
                _ = self.wfile.write(page)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers['Content-Length']))
            if self.path != '/results':
                self.send_response(200)
                self.end_headers()
                _ = self.wfile.write(b'{"new":[]}')
                return
            results.append(cast(list[str], json.loads(body)))
            complete.set()
            self.send_response(204)
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    if run_probe is not None:
        run_probe(BrowserProbe, complete, f"/?page={identity}")
    else:
        with ThreadingHTTPServer(('127.0.0.1', 0), BrowserProbe) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
            thread.start()
            try:
                destination = f'http://127.0.0.1:{server.server_port}/?page={identity}'
                browser = shared_firefox()
                open_tab = browser.page if failed_markup else browser.single_origin_page
                with open_tab(destination, 1600, 900):
                    case.assertTrue(complete.wait(45), 'Firefox did not post the status result.')
            finally:
                complete.set()
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)
    case.assertEqual(results, [[]], 'The real page loader must complete every status check.')


NEWER_SCRIPT_PROBE = r"""<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const send=()=>navigator.sendBeacon('/results',JSON.stringify(failures));
 const flush=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 const pause=milliseconds=>new Promise(resolve=>setTimeout(resolve,milliseconds));
 const until=async test=>{for(let wait=0;wait<60;wait++){try{if(await test()) return true;}catch(_){}await pause(50);}return false;};
 const line=()=>document.querySelector('[data-page-status]');
 const status=()=>line().dataset.state+': '+line().textContent.replace(/\s+/g,' ');
 const refresh=async()=>{document.dispatchEvent(new Event('visibilitychange'));for(let wait=0;wait<10;wait++){await flush();await pause(50);}};
 const placed=()=>PLACED;
 const expected=JSON.parse(sessionStorage.getItem('reload-probe') || 'null');
 if(expected){
  sessionStorage.removeItem('reload-probe');
  if(document.readyState!=='complete') await new Promise(resolve=>addEventListener('load',resolve,{once:true}));
  for(let wait=0;wait<10;wait++){await flush();await pause(50);}
  check(expected.ready,'the page reloaded before the hold ended');
  check(expected.top>0,'the end of the hold keeps a scrolled place');
  check(Math.abs(scrollY-expected.top)<=1,'the reload keeps the scroll place: '+scrollY+' not '+expected.top);
  check(placed(),'the reload keeps the open place');
  if(expected.saves) check(sessionStorage.getItem('reload-probe-timeout'),'the save ends by its timeout');
  sessionStorage.removeItem('reload-probe-timeout');
  send();return;
 }
 try{
  frameElement.style.width='1280px';frameElement.style.height='300px';await flush();
  PLACE
  await flush();
  check(scrollY>0 && placed(),'the probe starts at a scrolled place');
  // A reload before ready() is a failure. The reload must keep the scroll place that the page has when it unloads.
  // The end of a hold can move that place, for example by scroll anchoring when a picker closes.
  const ready=()=>sessionStorage.setItem('reload-probe',JSON.stringify({ready:true,top:scrollY,saves:SAVES}));
  sessionStorage.setItem('reload-probe',JSON.stringify({ready:false,top:scrollY,saves:SAVES}));
  addEventListener('pagehide',()=>{
   const probe=JSON.parse(sessionStorage.getItem('reload-probe') || 'null');
   if(probe) sessionStorage.setItem('reload-probe',JSON.stringify({...probe,top:scrollY}));
  });
  sessionStorage.removeItem('reload-probe-timeout');
  const newer=NEWER,realFetch=window.fetch;
  let posts=0,timedOut=false;
  window.fetch=(url,options)=>{
   // The save never answers, so only its timeout signal can end it. The reload after it checks the marker.
   if(SAVES && options?.method==='POST'){
    posts++;
    return new Promise((_,reject)=>options.signal?.addEventListener('abort',()=>{
     timedOut=true;sessionStorage.setItem('reload-probe-timeout','1');reject(options.signal.reason);
    },{once:true}));
   }
   return newer(url,options,realFetch) ?? realFetch(url,options);
  };
  const type=(field,words)=>{field.value=words;field.dispatchEvent(new Event('input',{bubbles:true}));};
  START
  if(SAVES) check(await until(()=>posts>0),'the save starts');
  if(HOLDS){
   const shown=['Failed','Late'];
   await refresh();
   check(!shown.includes(line().dataset.state) && !/newer|reload/i.test(status()),'the hold defers the reload with no status text: '+status());
   // A held reload answers now, so a hold that outlasts the age limit does not show Late.
   const now=Date.now,options=JSON.parse(line().dataset.statusOptions);
   Date.now=()=>now()+(options.ageLimit+5)*1000;
   await refresh();
   check(!shown.includes(line().dataset.state) && !/newer|reload/i.test(status()),'a long hold shows no status text: '+status());
   Date.now=now;
   // A save timeout ends the hold, so the checks above must run while the save still waits.
   if(SAVES) check(!timedOut,'the hold checks run before the save timeout');
   ready();
   // The end of the hold reloads the page at once. No refresh call follows.
   END
  }else{
   ready();
   await refresh();
  }
  // A save waits for its timeout, then the page reloads.
  for(let wait=0;wait<100;wait++) await pause(100);
  sessionStorage.removeItem('reload-probe');
  failures.push('the page did not reload; its status is '+status());
 }catch(error){failures.push(String(error));}
 send();
})();</script>"""


def newer_script_reload_results(page: str, *, newer: str, place: str, start: str, placed: str = "true",
                                holds: bool = True, saves: bool = False, end: str = "") -> list[list[str]]:
    """Check when Firefox reloads a page and whether it keeps the scroll position.

    `newer` supplies the refresh response. `place` scrolls the page and `placed` checks the open content.
    `start` sets the initial state. Use `type(field, words)` to set a draft.
    With `holds`, verify the held reload shows no status text, then run `end` to release the hold.
    With `saves`, wait for the save timeout to release the hold.
    """
    probe = (NEWER_SCRIPT_PROBE.replace("PLACED", placed).replace("PLACE", place).replace("START", start)
             .replace("END", end).replace("HOLDS", "true" if holds else "false")
             .replace("SAVES", "true" if saves else "false").replace("NEWER", newer))
    return firefox_probe_results(page.replace("</body>", probe + "</body>").encode())
