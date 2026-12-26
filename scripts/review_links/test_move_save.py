"""Press Save in the Move window with real clicks, real keys and the real preview code."""

from __future__ import annotations

import json
import queue
import re
import shutil
import threading
import time
import unittest
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler
from typing import TypedDict, cast, override
from unittest.mock import patch

from scripts.accounts import accounts
from scripts.agents import test_set_model
from scripts.herdr import herdr
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import staff
from scripts.review_links import console, test_accounts_page
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox
from scripts.review_links.server_test_support import JoiningHTTPServer

DIALOG = "[data-move-dialog] "
ENTER = chr(0xE007)
SAVE = DIALOG + "[data-move-submit]"
REGISTRY = test_set_model.REGISTRY.replace("producer=claude:fable:high", "producer=claude:opus:high").replace(
    "worker=codex:gpt-6.1-sol:medium", "worker=codex:gpt-6.1-sol:high").replace(
        "gpt-6-astra=medium,high", "gpt-6-astra=medium,high,xhigh")


class SavedMove(TypedDict):
    action: str
    scope: dict[str, str]
    target: dict[str, str]
    request_id: str
    preview_id: str


@dataclass
class PreviewServer:
    """Keep each real preview until the test releases it, and record each saved move."""

    reply: Callable[[bytes], tuple[int, dict[str, object]]]
    asked: queue.Queue[bytes] = field(default_factory=lambda: queue.Queue[bytes]())
    release: threading.Event = field(default_factory=threading.Event)
    submits: queue.Queue[SavedMove] = field(default_factory=lambda: queue.Queue[SavedMove]())


@dataclass(frozen=True)
class MoveWindow:
    """The Move window in Firefox. A person can do each action here."""

    browser: MarionetteFirefox
    server: PreviewServer
    address: str

    def element(self, selector: str) -> str:
        found = cast(dict[str, dict[str, str]], self.browser.command(
            "WebDriver:FindElement", {"using": "css selector", "value": selector}))
        return next(iter(found["value"].values()))

    def click(self, selector: str) -> None:
        _ = self.browser.command("WebDriver:ElementClick", {"id": self.element(selector)})

    def keys(self, selector: str, text: str) -> None:
        _ = self.browser.command("WebDriver:ElementSendKeys", {"id": self.element(selector), "text": text})

    def read(self, expression: str) -> object:
        return self.browser.script(f"return {expression};", [])

    def wait(self, expression: str) -> bool:
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while not (found := bool(self.read(expression))) and time.monotonic() < deadline:
            time.sleep(0.02)
        return found

    def text(self, selector: str) -> str:
        return str(self.read(f"document.querySelector({json.dumps(selector)})?.textContent ?? ''"))

    def open(self, entry: str) -> None:
        _ = self.wait(f"document.querySelector({json.dumps(entry)})?.getClientRects().length")
        self.click(entry)

    def model(self, name: str) -> None:
        self.click(DIALOG + "[data-pilot-model]")
        choices = f"[...document.querySelectorAll({json.dumps(DIALOG + '[role=listbox] [data-index]')})]"
        index = self.read(f"{choices}.find(choice=>choice.textContent.includes({json.dumps(name)})).dataset.index")
        self.click(DIALOG + f"[role=listbox] [data-index='{index}']")

    def effort(self, name: str) -> None:
        self.click(DIALOG + f"[data-pilot-effort] option[value={name}]")

    def account(self, name: str) -> None:
        self.click(DIALOG + f"[name=target][value={name}]")

    def when(self, name: str) -> None:
        self.click(DIALOG + f"[name=when][value={name}]")

    def save_is_active(self) -> bool:
        return self.read(f"!document.querySelector({json.dumps(SAVE)}).disabled") is True


@unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser behavior")
class MoveSaveTests(unittest.TestCase):
    """Each change makes Save active before the preview comes, and one press saves one move."""

    fixture: test_set_model.SetModelTests = test_set_model.SetModelTests()

    @contextmanager
    def move_window(self, *, request_seconds: int = TEST_HANG_GUARD_SECS) -> Generator[MoveWindow]:
        pages = set_up_fixture(self.addCleanup, test_accounts_page.AccountsPageTests(
            test_accounts_page.AccountsPageTests.test_live_role_move_sends_the_profile_and_the_account.__name__))
        page = pages.pilot_form_fixture(normal=True, include_workers_choice=True, all_targets=True)
        for old, new in (("'producer-1'", "'staff-morty'"), ("'worker-1'", "'staff-impl'"),
                         ("'claude:fable':[{label:'claude2',left:'60.0%',fable:'68.0%',picked:true}]", "'claude:fable':claudeCapacity"),
                         ("'codex:sol:high','codex:astra:xhigh'];",
                          "'codex:sol:low','codex:sol:high','codex:sol:persistent','codex:astra:xhigh'];"),
                         # The page fixture answers all reads. A preview goes to the real server code.
                         (" if(request.action==='preview'){\n",
                          " if(request.action==='preview') return realFetch(path,options);\n if(false){\n"),
                         (" submits.push(request);\n",
                          " submits.push(request);await realFetch('/submits',{method:'POST',body:options.body});\n")):
            self.assertTrue(old in page, old)
            page = page.replace(old, new)
        page = re.sub(r'(data-request-timeout-seconds=\\?")\d+', rf"\g<1>{request_seconds}", page)
        self.fixture = set_up_fixture(self.addCleanup, test_set_model.SetModelTests())
        _ = self.fixture.registry.write_text(REGISTRY)
        self.fixture.write_catalog(self.fixture.root / ".claude3", test_set_model.OPUS_ID)
        morty = self.fixture.live_producer("morty", "Opus 5.5 high")
        morty = replace(morty[0], home=staff.SessionHome(self.fixture.root / ".claude3")), morty[1]
        test_set_model.FakeHerdr.fixtures["morty"].account_home = self.fixture.root / ".claude3"
        worker = replace(self.fixture.member("impl", "worker"), role=staff.KnownWorkerRole("impl"),
                         home=staff.SessionHome(self.fixture.root / ".codex1"))
        def capacity(tool: str, *_details: object) -> accounts.ProfileAccountCapacity:
            return accounts.ProfileAccountCapacity(f"{tool}1", tuple(
                accounts.PickReason(f"{tool}{number}", accounts.NoWindow(), accounts.NoWindow(), "ready") for number in (1, 2, 3)))

        def foreground(pane: str, kind: str) -> herdr.ForegroundLaunch:
            return herdr.ForegroundLaunch(self.fixture.native_pane_process(pane, kind, 0), 1, str(self.fixture.root), ["claude"])

        with (self.fixture.live_role(morty, label="claude3"),
              patch.object(accounts, "profile_account_capacity", side_effect=capacity),
              patch.object(test_set_model.FakeHerdr, "foreground_launch", side_effect=foreground),
              staff.supplied_snapshot(staff.StaffSnapshot((morty[0], worker))),
              patch.object(accounts, "workers_to_restart", return_value=(worker,))):
            context = copy_context()

            def preview(body: bytes) -> dict[str, object]:
                request = console.accounts_move_request(cast(object, json.loads(body)))
                if not request.request_id.startswith("timed-"):
                    return console.accounts_move(request)
                return console.accounts_move_reply(accounts.preview_move(
                    request.scope, request.target, request.request_id, pilot=True, scheduled=True), scope=request.scope)

            def reply(body: bytes) -> tuple[int, dict[str, object]]:
                try:
                    return 200, context.copy().run(preview, body)
                except (ValueError, staff.StaffRefused) as error:
                    return 400, {"state": "refused", "reason": str(error)}

            server = PreviewServer(reply)
            with served_page(page.encode(), server) as destination, shared_firefox().page(destination, 1440, 1000, dark=True):
                try:
                    shared_firefox().wait_for_load(destination)
                    yield MoveWindow(shared_firefox(), server, destination)
                finally:
                    server.release.set()

    def assert_active_then_saved(self, window: MoveWindow, entry: str, change: Callable[[], None], scope: dict[str, str],
                                 target: dict[str, str], *, enter: bool = False) -> None:
        """Save is active while the preview waits. The press acts at once and saves the choice one time."""
        window.server.release.clear()
        window.open(entry)
        change()
        asked = cast(SavedMove, json.loads(window.server.asked.get(timeout=TEST_HANG_GUARD_SECS)))
        while asked["target"] != target or asked["scope"] != scope:
            asked = cast(SavedMove, json.loads(window.server.asked.get(timeout=TEST_HANG_GUARD_SECS)))
        self.assertTrue(window.save_is_active(), "Save is grey while the preview waits.")
        if enter:
            window.keys(SAVE, ENTER)
        else:
            window.click(SAVE)
        self.assertFalse(window.read(f"document.querySelector({json.dumps(DIALOG.strip())}).open"), "The press closes the window.")
        self.assertTrue(window.read("document.querySelector('[data-move-running]')"), "The row shows the move at once.")
        self.assertFalse(window.read(f"document.querySelector({json.dumps(entry)})"), "The row offers no second move.")
        self.assertTrue(window.server.submits.empty(), "No move starts before its preview.")
        window.server.release.set()
        saved = window.server.submits.get(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((saved["scope"], saved["target"], saved["request_id"]), (scope, target, asked["request_id"]))
        self.assertTrue(saved["preview_id"])
        self.assertTrue(window.wait("!document.querySelector('[data-move-running]')"), "The server names the move.")
        self.assertTrue(window.server.submits.empty(), "One press saves one move.")

    def test_each_change_of_a_role_can_be_saved_before_its_preview(self) -> None:
        producer = "[data-pilot-role=producer] [data-move-profile-entry=role]"
        worker = "[data-pilot-role=impl] [data-move-profile-entry=role]"
        with self.move_window() as window:
            def model_and_effort() -> None:
                window.effort("medium")
                window.model("fable")

            def program() -> None:
                window.model("sol")
                window.account("codex2")

            def after_a_percent() -> None:
                window.when("percent")
                window.effort("medium")

            cases: tuple[tuple[str, str, Callable[[], None], str, str], ...] = (
                (producer, "producer", lambda: window.effort("medium"), "claude:opus:medium", "claude3"),
                (producer, "producer", lambda: window.model("fable"), "claude:fable:medium", "claude3"),
                (producer, "producer", model_and_effort, "claude:fable:medium", "claude3"),
                (producer, "producer", lambda: window.account("claude2"), "claude:opus:high", "claude2"),
                (producer, "producer", program, "codex:sol:high", "codex2"),
                (worker, "impl", lambda: window.model("astra"), "codex:astra:xhigh", "codex1"),
                (worker, "impl", lambda: window.account("codex2"), "codex:sol:high", "codex2"),
                (producer, "producer", after_a_percent, "claude:opus:medium", "claude3"),
            )
            for entry, role, change, profile, account in cases:
                with self.subTest(role=role, profile=profile, account=account):
                    window.browser.refresh(window.address)
                    self.assert_active_then_saved(window, entry, change, {"role": role},
                                                  {"profile": profile, "account": account})

    def test_each_change_of_a_member_can_be_saved_before_its_preview(self) -> None:
        entry = "[data-profile-member=staff-morty] [data-move-profile-entry=change]"
        scope = {"group": "producers", "member": "staff-morty"}
        with self.move_window() as window:
            def effort_and_account() -> None:
                window.effort("medium")
                window.account("claude2")

            # A change of model or effort keeps the member's current account.
            for change, target in ((lambda: window.effort("medium"), {"profile": "claude:opus:medium", "account": "claude3"}),
                                   (lambda: window.model("fable"), {"profile": "claude:fable:medium", "account": "claude3"}),
                                   (lambda: window.account("claude2"), {"account": "claude2"}),
                                   (effort_and_account, {"profile": "claude:opus:medium", "account": "claude2"})):
                with self.subTest(target=target):
                    window.browser.refresh(window.address)
                    if not window.read(f"document.querySelector({json.dumps(entry)})?.getClientRects().length"):
                        window.open("[data-role-toggle=producer]")
                    self.assert_active_then_saved(window, entry, change, scope, target, enter=True)

    def test_the_window_names_the_sessions_when_the_preview_comes(self) -> None:
        with self.move_window() as window:
            window.open("[data-pilot-role=producer] [data-move-profile-entry=role]")
            window.effort("medium")
            _ = window.server.asked.get(timeout=TEST_HANG_GUARD_SECS)
            self.assertTrue(window.save_is_active(), "Save is grey while the preview waits.")
            self.assertEqual(window.text(DIALOG + "[data-move-hint]"), "")
            window.server.release.set()
            self.assertTrue(window.wait(f"document.querySelector({json.dumps(DIALOG + '[data-move-hint]')}).textContent"))
            self.assertEqual(window.text(DIALOG + "[data-move-hint]"),
                             "Save sets producers to opus · medium and restarts 1 session on claude3 now.")
            self.assertEqual((window.text(DIALOG + "[data-move-preview-count]"), window.text(DIALOG + "[data-move-preview-rows]")),
                             ("1 session restarts", "morty"))
            self.assertTrue(window.save_is_active())

    def test_the_window_keeps_its_height_during_a_change(self) -> None:
        window_box = f"document.querySelector({json.dumps(DIALOG.strip())}).getBoundingClientRect()"
        with self.move_window() as window:
            preview = f"document.querySelector({json.dumps(DIALOG + '[data-move-preview]')})"

            def places() -> tuple[int, int, float, float]:
                save = f"document.querySelector({json.dumps(SAVE)}).getBoundingClientRect().top"
                hint = f"document.querySelector({json.dumps(DIALOG + '[data-move-hint]')}).getBoundingClientRect().top"
                return (round(cast(float, window.read(window_box + ".height"))), round(cast(float, window.read(save))),
                        cast(float, window.read(preview + ".getBoundingClientRect().top")), cast(float, window.read(hint)))

            for role, model in (("producer", "fable"), ("impl", "astra")):
                with self.subTest(role=role):
                    window.server.release.clear()
                    window.browser.refresh(window.address)
                    window.open(f"[data-pilot-role={role}] [data-move-profile-entry=role]")
                    self.assertTrue(window.read(preview + ".getClientRects().length"))
                    self.assertEqual(window.text(DIALOG + "[data-move-preview-count]"), "0 sessions restart")
                    opened = places()
                    window.click(DIALOG + "[data-pilot-model]")
                    self.assertEqual(places(), opened, "The list of models covers the window and does not push it.")
                    window.model(model)
                    self.assertEqual(window.text(DIALOG + "[data-move-preview-count]"), "")
                    self.assertEqual(places(), opened, "The window waits at the same height.")
                    window.server.release.set()
                    self.assertTrue(window.wait(f"document.querySelector({json.dumps(DIALOG + '[data-move-hint]')}).textContent"))
                    self.assertEqual(places(), opened, "The names of the sessions use the room of the window.")

                    if role == "producer":
                        self.assertEqual(window.text(DIALOG + "[data-move-preview-rows]"), "morty")
                        window.server.release.clear()
                        with patch.object(accounts, "preview_move", side_effect=ValueError("The account is not ready.")):
                            window.account("claude1")
                            self.assertEqual(window.text(DIALOG + "[data-move-preview-count]"), "1 session restarts")
                            self.assertEqual(window.text(DIALOG + "[data-move-preview-rows]"), "morty")
                            window.server.release.set()
                            error = f"document.querySelector({json.dumps(DIALOG + '[data-move-error]')})"
                            hint = DIALOG + "[data-move-hint]"
                            reason = "Save is not available. The account is not ready."
                            self.assertTrue(window.wait(f"document.querySelector({json.dumps(hint)}).textContent === {json.dumps(reason)}"))
                            self.assertEqual(window.text(hint), reason)
                            self.assertFalse(window.save_is_active())
                            self.assertTrue(window.read(f"{error}.hidden"))
                        self.assertTrue(window.read(preview + ".getClientRects().length"))
                        self.assertEqual(window.text(DIALOG + "[data-move-preview-count]"), "")
                        self.assertEqual(window.text(DIALOG + "[data-move-preview-rows]"), "")

    def test_a_model_without_the_selected_effort_selects_high(self) -> None:
        with self.move_window() as window:
            window.open("[data-pilot-role=producer] [data-move-profile-entry=role]")
            window.effort("medium")
            window.model("sol")
            efforts = f"document.querySelector({json.dumps(DIALOG + '[data-pilot-effort]')})"
            self.assertEqual(window.read(f"[...{efforts}.options].map(option=>option.value)"), ["low", "high", "persistent"])
            self.assertEqual(window.read(efforts + ".value"), "high")

    def test_a_preview_without_an_answer_ends_with_a_reason(self) -> None:
        entry = "[data-pilot-role=producer] [data-move-profile-entry=role]"
        failure = "[data-pilot-role=producer] .move-failed"
        with self.move_window(request_seconds=1) as window:
            window.open(entry)
            window.effort("medium")
            self.assertTrue(window.wait(f"!document.querySelector({json.dumps(DIALOG + '[data-move-error]')}).hidden"))
            self.assertTrue(window.save_is_active(), "Save stays active with the reason.")
            window.click(SAVE)
            self.assertTrue(window.wait(f"document.querySelector({json.dumps(failure)})"), "The row names the failure.")
            self.assertEqual(window.text(failure), "Not moved: The operation timed out.")
            self.assertTrue(window.server.submits.empty(), "No move starts without a preview.")

    def test_a_refused_choice_names_its_reason_in_the_row(self) -> None:
        with (self.move_window() as window,
              patch.object(accounts, "preview_move", side_effect=ValueError("The account is not ready."))):
            window.open("[data-pilot-role=producer] [data-move-profile-entry=role]")
            window.effort("medium")
            _ = window.server.asked.get(timeout=TEST_HANG_GUARD_SECS)
            window.click(SAVE)
            window.server.release.set()
            failure = "[data-pilot-role=producer] .move-failed"
            self.assertTrue(window.wait(f"document.querySelector({json.dumps(failure)})"))
            self.assertEqual(window.text(failure), "Not moved: The account is not ready.")
            self.assertTrue(window.server.submits.empty())


@contextmanager
def served_page(page: bytes, server: PreviewServer) -> Generator[str]:
    class Handler(BaseHTTPRequestHandler):
        def answer(self, status: int, kind: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)

        def do_GET(self) -> None:
            self.answer(200, "text/html; charset=utf-8", page)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/submits":
                server.submits.put(cast(SavedMove, json.loads(body)))
                self.answer(200, "application/json", b"{}")
                return
            if self.path != "/accounts":
                self.answer(200, "application/json", b"{}")
                return
            server.asked.put(body)
            status, reply = server.reply(body)
            _ = server.release.wait(TEST_HANG_GUARD_SECS)
            try:
                self.answer(status, "application/json", json.dumps(reply).encode())
            except OSError:
                pass  # The page stopped this request.

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    with JoiningHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}/accounts"
        finally:
            http.shutdown()
            thread.join(TEST_HANG_GUARD_SECS)
