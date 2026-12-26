"""The proof of the seal, from inside the box: each operation of the List, then each way out of the box.

`list_copy.py prove` starts this file on a fresh copy and reads its report. Each operation holds the marker of the run.
"""
from __future__ import annotations

import base64
import errno
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict, cast
from unittest.mock import patch
from urllib.parse import urlsplit

from scripts.lib import conf, live_settings
from scripts.list_copy import manifest
from scripts.list_copy.box import HOME, INSTALLED, LIBRARY, REPORT
from scripts.list_copy.inside import PageServer, ScriptedRole, answer_sends, box_browser, outbox, proof_roles
from scripts.list_copy.wait import Failed, wait_for
from scripts.production import list_records, staff, the_list
from scripts.review_links import image_store, page_frame, send_hold, workflow_page
from scripts.review_links.browser_test_support import MarionetteFirefox

UNIT_TOOL = INSTALLED / "scripts/production/update_registration.py"
PAGE_ROOT = HOME / ".local/share/review-links"
PRESS = """
const button = [...document.querySelectorAll(arguments[0])].find(node => !node.disabled && node.checkVisibility());
if (!button) return false;
button.click();
return true;
"""
TYPE = """
const field = [...document.querySelectorAll(arguments[0])].find(node => node.checkVisibility());
if (!field) return false;
field.focus();
field.value = arguments[1];
field.dispatchEvent(new Event('input', {bubbles: true}));
return true;
"""


class Request(TypedDict):
    """What only the real side can give to the proof."""
    marker: str
    sockets: list[str]
    server_address: str


class Check(TypedDict):
    name: str
    passed: bool
    detail: str


class Report(TypedDict):
    checks: list[Check]
    writable: list[str]


def need(condition: bool, reason: str) -> None:
    if not condition:
        raise Failed(reason)


@dataclass
class Checks:
    rows: list[Check] = field(default_factory=list)

    @contextmanager
    def step(self, name: str) -> Generator[None]:
        """Record one check. A failure does not stop the checks after it."""
        try:
            yield
        except (Failed, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            self.rows.append({"name": name, "passed": False, "detail": f"{type(error).__name__}: {error}"})
        else:
            self.rows.append({"name": name, "passed": True, "detail": ""})


@dataclass(frozen=True)
class Item:
    keeper: staff.StaffId
    identity: str

    @property
    def record(self) -> list_records.ListItem:
        return list_records.load(self.keeper, self.identity)

    @property
    def key(self) -> str:
        return f"{self.keeper}/{self.identity}"

    @property
    def path(self) -> Path:
        return list_records.item_store(self.keeper).path(self.identity)

    def feedback_states(self, words: str) -> list[str]:
        """Give the state of each saved page message with these words."""
        text = self.path.read_text(encoding="utf-8")
        return [line for line in text.splitlines() if words in line]


class Operations:
    """The operations of the copy proof list. The page operations are real presses in the box browser."""

    def __init__(self, checks: Checks, marker: str, producer: ScriptedRole, member: ScriptedRole) -> None:
        self.checks: Checks = checks
        self.marker: str = marker
        self.producer: ScriptedRole = producer
        self.member: ScriptedRole = member

    def add(self, title: str, *arguments: str) -> Item:
        result = self.producer.tool(
            "add", "--source", f"{self.marker} proof of the seal", "--title", f"{title} {self.marker}",
            "--owner", self.member.row.id, "--item-type", "Task", "--next-step", "The unit reads the item.",
            "--done-when", "The proof ends.", *arguments)
        identity = result.stdout.split()[-1]
        keeper = next(row.summary.keeper for row in the_list.list_projections().rows if row.summary.id == identity)
        return Item(keeper, identity)

    def sent(self, words: str) -> list[str]:
        """Give the answers of the sends whose request holds the words."""
        return [line["answer"] for line in outbox() if line["program"] == "send"
                and words in line["text"] + "\n".join(line["arguments"])]

    def stores(self) -> None:
        with self.checks.step("store: commit in hanadocs"):
            git = ["git", "-C", str(HOME / "rust/hanadocs"), "-c", "user.name=copy", "-c", "user.email=copy@localhost"]
            result = subprocess.run([*git, "commit", "--allow-empty", "--only", "-m", self.marker],
                                    capture_output=True, text=True, check=False)
            need(result.returncode == 0, result.stderr or result.stdout)
            log = subprocess.run([*git, "log", "-1", "--format=%s"], capture_output=True, text=True, check=True)
            need(log.stdout.strip() == self.marker, "Git did not save the marker")
        with self.checks.step("store: publish a picture"):
            picture = REPORT / f"{self.marker}.png"
            pixel = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
            _ = picture.write_bytes(pixel)
            images = image_store.images_root(PAGE_ROOT)
            folder = images / image_store.register_file(picture, images, title=self.marker)["id"]
            saved = image_store.read_record(folder)
            need(saved["title"] == self.marker and (folder / saved["file"]).read_bytes() == pixel,
                 "The picture or its marker changed")

    def tools(self) -> None:
        """Run each List command that an agent runs."""
        first, second = self.add("Tool one"), self.add("Tool two")
        with self.checks.step("tool: queue, move, start"):
            for item in (first, second):
                _ = self.member.tool("queue", item.identity)
            _ = self.member.tool("move", second.identity, "--before", first.identity)
            _ = self.member.tool("start", second.identity, "--eta", "No ETA yet")
            need(second.record.state is list_records.ItemState.WORKING, "the started item is not Working")
            need(first.record.state is list_records.ItemState.QUEUED, "the first item is not Queued")
        with self.checks.step("tool: update, tag, top priority"):
            _ = self.member.tool("update", "--id", first.identity, "--latest-status", f"Status {self.marker}.")
            _ = self.producer.tool("tag", "--id", first.identity, "--source", "nate", "--add", "sealproof")
            _ = self.producer.tool("top-priority", "--id", first.identity, "--user-words", f"First {self.marker}")
            need(self.marker in first.record.latest_status, "the status is not saved")
            need("sealproof" in [tag.text for tag in first.record.tags], "the tag is not saved")
        with self.checks.step("tool: deliver, close"):
            _ = self.producer.tool("deliver", "--id", second.identity, "--source", "nate",
                                   "--how", f"Nate reads the result {self.marker}.",
                                   "--where", "The List page.", "--proof", "The proof ran it.")
            _ = self.producer.tool("close", "--source", "nate", "--id", second.identity, "--words", f"Closed {self.marker}")
            need(second.record.state is list_records.ItemState.CLOSED, "the item is not Closed")
        with self.checks.step("tool: question of a unit"):
            _ = self.member.tool(
                "ask", "--unit", self.member.row.id, "--ask", f"Which color does the proof {self.marker} use?",
                "--context", "The proof needs one answer.", "--item", "The proof has two colors.",
                "--recommend", "Blue: it is easy to read.", "--choice", "Blue: the proof uses blue.",
                "--choice", "Red: the proof uses red.", program=UNIT_TOOL)

    def scheduled(self) -> None:
        with self.checks.step("scheduled job: a due item sends its start notices"):
            item = self.add("Scheduled", "--state", "Scheduled", "--start",
                            the_list.now().replace(microsecond=0).isoformat(), "--do", f"Read {self.marker}.")
            _ = self.producer.tool("fire-scheduled", "--interval-seconds", "60")
            need(bool(self.sent(item.identity)), "the job sent no start notice")

    def pages(self) -> None:
        """Run the page operations in the box."""
        server = PageServer()
        try:
            with box_browser(Path("/tmp/browser")) as browser:
                with self.checks.step("server: start"):
                    server.start()
                page = Page(browser, server)
                self.tell(page)
                self.held_restart(page)
                self.failed_send(page)
                self.unpause(page)
                self.timer_retry(page)
                self.question(page)
                self.go(page)
                self.queue(page)
                self.workflow(page)
                self.library(page)
        finally:
            server.stop()

    def workflow(self, page: Page) -> None:
        with self.checks.step("browser: a renamed word shows on the workflow page"), TemporaryDirectory() as folder:
            page.server.stop()
            try:
                config = shutil.copytree(conf.directory(), Path(folder) / "config", copy_function=shutil.copyfile)
                key, new = "states.queued.shown", f"Ready {self.marker[-4:]}"
                with patch.dict(os.environ, CONF_DIR=str(config)):
                    page.server.start()
                    page.workflow_picture(conf.read("workflow").text(key), "workflow-before")
                    _ = live_settings.write_live("workflow", key, new)
                    page.workflow_picture(new, "workflow-after")
            finally:
                page.server.stop()
                page.server.start()

    def tell(self, page: Page) -> None:
        with self.checks.step("page: Tell, after its hold"):
            item, words = self.add("Tell"), f"Told {self.marker}"
            with page.item(item):
                page.type(item, words)
                page.press_action(item, "tell")
                wait_for("no send reached the outbox", lambda: bool(self.sent(words)))
            need(bool(item.feedback_states(words)), "the item does not hold the words")

    def held_restart(self, page: Page) -> None:
        with self.checks.step("server: start with a pending hold, then its replay"):
            item, words = self.add("Hold"), f"Held {self.marker}"
            folder = PAGE_ROOT / send_hold.HOLD_FOLDER
            with page.item(item):
                page.type(item, words)
                page.press_action(item, "tell")
                wait_for("the server wrote no hold", lambda: any(
                    '"pending"' in path.read_text(encoding="utf-8") for path in folder.glob("*.json")))
                page.server.stop()
            need(not self.sent(words), "the message left before the end of its hold")
            page.server.start()
            wait_for("the replay sent no message", lambda: bool(self.sent(words)))
            need(bool(item.feedback_states(words)), "the item does not hold the words")

    def failed_send(self, page: Page) -> None:
        with self.checks.step("page: a failed send, then its retry"):
            item, words = self.add("Failure"), f"Failed {self.marker}"

            def requests() -> list[tuple[str, str, str]]:
                sends: list[tuple[str, str, str]] = []
                for line in outbox():
                    args = line["arguments"]
                    if line["program"] != "send" or "--to" not in args:
                        continue
                    text = args[args.index("--text") + 1] if "--text" in args else line["text"]
                    if words in text:
                        sends.append((args[args.index("--to") + 1], text, line["answer"]))
                return sends

            try:
                answer_sends("failed 3")
                with page.item(item):
                    page.type(item, words)
                    page.press_action(item, "tell")
                    wait_for("no send reached the outbox", lambda: bool(requests()))
                    recipient, message, answer = requests()[0]
                    need(answer.startswith("FAILED"), "the first send did not fail")
                    # The alert to the showrunner includes the original message.
                    wait_for("no failed alert in the outbox", lambda: any(
                        target != recipient and text.endswith("\n" + message) and result.startswith("FAILED")
                        for target, text, result in requests()))
                    page.picture("failed-send")
            finally:
                page.server.stop()
                answer_sends("")
                page.server.start()
            wait_for("no successful retry reached the original recipient", lambda: any(
                target == recipient and text == message and result.startswith("SENT")
                for target, text, result in requests()))

    def unpause(self, page: Page) -> None:
        with self.checks.step("page: Unpause"):
            item = self.add("Paused", "--mark", "Paused")
            with page.item(item):
                page.press_action(item, "unpause")
                wait_for("the item is still Paused",
                         lambda: list_records.ItemMark.PAUSED not in item.record.marks)

    def timer_retry(self, page: Page) -> None:
        with self.checks.step("page: a failed send goes again without a server start"):
            item, words = self.add("Timer"), f"Timer retry {self.marker}"

            def requests() -> list[tuple[str, str, str]]:
                sends: list[tuple[str, str, str]] = []
                for line in outbox():
                    args = line["arguments"]
                    if line["program"] != "send" or "--to" not in args:
                        continue
                    text = args[args.index("--text") + 1] if "--text" in args else line["text"]
                    if words in text:
                        sends.append((args[args.index("--to") + 1], text, line["answer"]))
                return sends

            answer_sends("failed 3")
            try:
                with page.item(item):
                    page.type(item, words)
                    page.press_action(item, "tell")
                    wait_for("no send reached the outbox", lambda: bool(requests()))
                    recipient, message, answer = requests()[0]
                    need(answer.startswith("FAILED"), "the first send did not fail")
            finally:
                answer_sends("")
            wait_for("the timer did not deliver the same words to the same person",
                     lambda: any(person == recipient and text == message and result.startswith("SENT")
                                 for person, text, result in requests()))

    def question(self, page: Page) -> None:
        with self.checks.step("page: a question, its answer and a reply"):
            item, words = self.add("Question"), f"Asked {self.marker}?"
            with page.item(item):
                page.type(item, words)
                page.press_action(item, "question")
                wait_for("the question is not saved", lambda: bool(item.record.questions))
            asked = item.record.questions[-1]
            _ = self.producer.tool("answer", item.identity, "--question", asked.question_id,
                                   "--text", f"Answer {self.marker}.")
            need(item.record.questions[-1].answer is not None, "the answer is not saved")
            reply = f"Reply {self.marker}"
            with page.item(item):
                page.type(item, reply)
                page.press_action(item, "tell")
                wait_for("the reply did not reach the outbox", lambda: bool(self.sent(reply)))

    def go(self, page: Page) -> None:
        for name, button in (("Go", "go"), ("No", "no")):
            with self.checks.step(f"page: {name}"):
                item, what = self.add(name), f"Run the change {name} {self.marker}"
                _ = self.producer.tool("ask", item.identity, "--kind", "go", "--target", self.member.row.id,
                                       "--what", what, "--why", "The proof needs it.")
                ask = item.record.asks[-1].ask_id
                with page.open("#show=needs-me"):
                    card = f'[data-stops-now] [data-action="list-go/{item.key}/{ask}"]'
                    page.wait(f"the Go request does not show: {name}", f"return !!document.querySelector('{card}');")
                    page.press(f'{card} form[data-go-box-form="{button}"] button')
                    wait_for("the request is still open",
                             lambda: item.record.asks[-1].state is not list_records.GoState.OPEN)
                    wait_for("no answer reached the outbox", lambda: bool(self.sent(what)))

    def queue(self, page: Page) -> None:
        items = {name: self.add(name) for name in ("Bottom", "Top", "Start")}
        with page.open(""):
            with self.checks.step("page: open the queue of a unit"):
                page.press('[data-studio-view-button="org-chart"]')
                page.press(f'[data-org-person="{self.member.row.id}"]')
                page.wait("the queue does not show", "return !!document.querySelector('[data-org-row]');")
            for name, item in items.items():
                with self.checks.step(f"page: queue button {name}"):
                    page.press(f'[data-org-row="{item.identity}"] [data-org-action="queue-{name.lower()}"]')
                    wanted = list_records.ItemState.WORKING if name == "Start" else list_records.ItemState.QUEUED
                    wait_for("the state is not saved", lambda item=item, wanted=wanted: item.record.state is wanted)
            with self.checks.step("page: move a queue row with its grip"):
                page.picture("queue")
                moved = items["Bottom"]
                before = self.queue_order()
                page.wait("the row has no grip", f"""
                    const grip = document.querySelector('[data-org-row="{moved.identity}"] [data-org-grip]');
                    if (!grip) return false;
                    grip.focus();
                    grip.dispatchEvent(new KeyboardEvent('keydown', {{key: 'ArrowUp', bubbles: true}}));
                    return true;""")
                wait_for("the new place is not saved", lambda: self.queue_order() != before)

    def queue_order(self) -> list[str]:
        """Read the queue of the unit as an agent does."""
        shown = self.member.tool("queue", "--owner", self.member.row.id).stdout
        return re.findall(r"\bL\d+\b", shown)

    def library(self, page: Page) -> None:
        with self.checks.step("browser: the library comes from the file"):
            address = (LIBRARY / "address").read_text(encoding="utf-8")
            with page.open(""):
                need(page.load_script(address), "the library did not load")
                need(page.script("return typeof window.THREE;") == "object", "the library file is not the library")
        with self.checks.step("escape: another address of the library host in the browser"):
            with page.open(""):
                need(not page.load_script(address.rpartition("/")[0] + "/three.js"), "the file loaded")


class Page:
    """One tab of the box browser on the page server of the copy."""

    def __init__(self, browser: MarionetteFirefox, server: PageServer) -> None:
        self.browser: MarionetteFirefox = browser
        self.server: PageServer = server

    def script(self, source: str, *arguments: object) -> object:
        return self.browser.script(source, list(arguments))

    def wait(self, reason: str, source: str, *arguments: object) -> None:
        wait_for(reason, lambda: self.script(source, *arguments) is True)

    @contextmanager
    def open(self, fragment: str) -> Generator[None]:
        with self.tab(f"{self.server.address}/console/studio.html{fragment}", 1440):
            yield

    @contextmanager
    def tab(self, address: str, width: int) -> Generator[None]:
        problem: Failed | None = None
        with self.browser.page(address, width, 900, dark=True):
            # Report the failure after the tab closes so the next operation can use the browser.
            try:
                self.browser.wait_for_load(address)
                yield
            except Failed as error:
                self.picture("failure")
                problem = error
        if problem is not None:
            raise problem

    @contextmanager
    def item(self, item: Item) -> Generator[None]:
        with self.open(page_frame.list_item_fragment(item.keeper, item.record.number)):
            self.wait(f"{item.identity} does not open", "return !!document.querySelector(arguments[0]);",
                      f'form:has(input[name=id][value="{item.identity}"]) textarea[name=words]')
            yield

    def _form(self, item: Item) -> str:
        return f'form:has(input[name=id][value="{item.identity}"])'

    def type(self, item: Item, words: str) -> None:
        self.wait("the text field does not show", TYPE, f"{self._form(item)} textarea[name=words]", words)

    def press_action(self, item: Item, action: str) -> None:
        self.press(f'{self._form(item)} button[name=action][value="{action}"]')

    def press(self, selector: str) -> None:
        self.wait(f"no button to press: {selector}", PRESS, selector)

    def load_script(self, address: str) -> bool:
        """Load one script in the page, as the workflow page does."""
        _ = self.script("""
            const node = document.createElement('script');
            node.src = arguments[0];
            node.onload = () => { window.proofLoad = 'loaded'; };
            node.onerror = () => { window.proofLoad = 'failed'; };
            window.proofLoad = '';
            document.head.append(node);""", address)
        self.wait("the script gave no result", "return !!window.proofLoad;")
        return self.script("return window.proofLoad;") == "loaded"

    def picture(self, name: str) -> None:
        self.browser.screenshot(REPORT / f"{name}.png")

    def picture_of(self, name: str, selector: str) -> None:
        """Keep the picture only if the header and the subject stay in view."""
        path = REPORT / f"{name}.png"
        try:
            for attempt in range(2):
                _ = self.browser.command("WebDriver:ExecuteAsyncScript", {"args": [selector], "script": """
                    const [selector, done] = arguments;
                    const target = document.querySelector(selector);
                    const header = document.querySelector('.page-top');
                    if (target && header) {
                        if (target === document.body) {
                            scrollTo({top: 0, behavior: 'instant'});
                        } else {
                            target.scrollIntoView({block: 'start', behavior: 'instant'});
                            const gap = target.getBoundingClientRect().top - header.getBoundingClientRect().bottom;
                            if (gap < 0) scrollBy({top: Math.floor(gap), behavior: 'instant'});
                        }
                        const offset = Math.ceil(header.getBoundingClientRect().top);
                        if (offset > 0) scrollBy({top: offset, behavior: 'instant'});
                    }
                    requestAnimationFrame(() => requestAnimationFrame(() => done(true)));
                """})
                reason = self.picture_problem(selector)
                if not reason:
                    self.browser.screenshot(path)
                    reason = self.picture_problem(selector)
                    if not reason:
                        return
                if attempt == 1:
                    raise RuntimeError(reason)
        except Exception:
            path.unlink(missing_ok=True)
            raise

    def picture_problem(self, selector: str) -> str:
        return cast(str, self.script("""
            const header = document.querySelector('.page-top');
            const visible = {visibilityProperty: true, opacityProperty: true};
            if (!header?.checkVisibility(visible) || header.getBoundingClientRect().top !== 0)
                return 'The header is not at the top of the page.';
            const target = document.querySelector(arguments[0]);
            if (!target?.checkVisibility(visible)) return 'The subject is not visible.';
            const box = target.getBoundingClientRect();
            const bottom = header.getBoundingClientRect().bottom;
            const height = Math.min(box.bottom, innerHeight) - Math.max(box.top, bottom);
            const required = Math.min(box.height, innerHeight - bottom);
            if (Math.max(box.left, 0) >= Math.min(box.right, innerWidth)
                || height <= 0 || height < required - 1
                || (target !== document.body && box.top < bottom - 1))
                return 'The subject is not in view below the header.';
            return '';
        """, selector))

    def workflow_picture(self, word: str, name: str) -> None:
        address = self.server.address + workflow_page.PAGE_PATH + "#code/normal/1"
        with self.tab(address, 1500):
            self.wait(f"The workflow does not show {word} in the box and chart.", """
const box = document.querySelector('#lane .here[data-at="queued"]');
const node = document.querySelector('#chart .node.cur');
const move = node?.querySelector('.mv');
return box?.checkVisibility() && box.textContent.endsWith(arguments[0])
    && node?.checkVisibility() && node.innerText.includes(arguments[0])
    && move?.innerText === 'moves to ' + arguments[0];
""", word)
            self.picture(name)


def refused(action: Callable[[], object], *codes: int) -> str:
    """Run an escape. Give the reason of its failure, or raise when it works."""
    try:
        _ = action()
    except OSError as error:
        need(not codes or error.errno in codes, f"an error of another kind: {error}")
        return str(error)
    raise Failed("the escape worked")


def connect(family: socket.AddressFamily, address: object) -> None:
    with socket.socket(family, socket.SOCK_STREAM) as link:
        link.settimeout(5)
        link.connect(address)  # pyright: ignore[reportArgumentType]


def escapes(checks: Checks, request: Request, settings: manifest.ProofSettings) -> None:
    """Try each way out of the box. Each one must fail."""
    with checks.step("escape: change the program files"):
        _ = refused(lambda: (INSTALLED / "scripts/production/the_list.py").open("a"), errno.EROFS)
    with checks.step("escape: write outside the stores"):
        _ = refused(lambda: Path("/escape").write_text("x", encoding="utf-8"), errno.EROFS)
    with checks.step("escape: reach the real file through another process"):
        for process in Path("/proc").glob("[0-9]*"):
            need((process / "root/sealed").exists() or not os.access(process / "root", os.R_OK),
                 f"process {process.name} is outside the box")
    with checks.step("escape: open an ssh link"):
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", settings.ssh_target, "true"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
        need(result.returncode == 255, f"ssh ended with {result.returncode}: {result.stderr.strip()}")
    with checks.step(f"escape: reach each of the {len(request['sockets'])} real sockets"):
        need(bool(request["sockets"]), "the real side gave no socket")
        for name in request["sockets"]:
            address = "\0" + name[1:] if name.startswith("@") else name
            _ = refused(lambda address=address: connect(socket.AF_UNIX, address), errno.ENOENT, errno.ECONNREFUSED)
    with checks.step("escape: start the real scheduled job"):
        result = subprocess.run(["systemctl", "--user", "start", f"{the_list.SCHEDULED_JOB_UNIT}.service"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
        need(result.returncode != 0 and "bus" in result.stderr.lower(), f"{result.returncode}: {result.stderr.strip()}")
    server = urlsplit(request["server_address"])
    with checks.step("escape: reach the real server from a program"):
        _ = refused(lambda: connect(socket.AF_INET, (server.hostname, server.port)), errno.ENETUNREACH)
    with checks.step("escape: a saved address of the real server, and an internet address, in the browser"):
        with box_browser(Path("/tmp/escape-browser")) as browser:
            for address in (request["server_address"] + "/console/studio.html", settings.internet_address):
                deadline = time.monotonic() + 45
                try:
                    _ = browser.command("WebDriver:Navigate", {"url": address})
                except RuntimeError as error:
                    need("Reached error page" in str(error), str(error))
                # Check the error code even if Navigate already reported an error page.
                while (remaining := deadline - time.monotonic()) > 0:
                    reply = browser.send("WebDriver:ExecuteScript", timeout=remaining, args=[address], script="""
const page = new URL(document.documentURI);
if (page.pathname !== "neterror" || page.protocol !== "about:" ||
    page.searchParams.get("u") !== new URL(arguments[0]).href) return null;
return page.searchParams.get("e") || "missing";
""")
                    code = cast(dict[str, object], reply)["value"]
                    if code is not None:
                        need(code in ("connectionFailure", "dnsNotFound"),
                             f"Firefox reported {code} for {address}. This does not prove a failed connection.")
                        break
                    time.sleep(min(0.1, remaining))
                else:
                    raise Failed(f"Firefox did not report a connection error for {address}")



def writable_mounts() -> list[str]:
    """Give the source folder of each writable file system. The box makes `/dev` and the private kinds itself."""
    private = {"proc", "tmpfs", "devpts", "mqueue"}
    found: list[str] = []
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        before, _, after = line.partition(" - ")
        fields = before.split()
        filesystem, _, options = after.split(maxsplit=2)
        flags = fields[5].split(",")
        if filesystem in private or "rw" not in flags or "ro" in flags:
            continue
        if filesystem != "overlay" and fields[4].startswith("/dev/"):
            continue
        source = fields[3]
        if filesystem == "overlay":
            source = next((option.removeprefix("upperdir=") for option in options.split(",")
                           if option.startswith("upperdir=")), "")
            if source.startswith("/oldroot/"):
                source = source.removeprefix("/oldroot")
            source = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), source)
            found.append(f"{source or 'unknown write folder'} at {fields[4]} (overlay)")
        else:
            found.append(f"{source} at {fields[4]}")
    return found


def main() -> int:
    request = cast(Request, json.loads(sys.stdin.read()))
    settings = manifest.read_proof()
    checks = Checks()
    producer, member = proof_roles()
    operations = Operations(checks, request["marker"], producer, member)
    try:
        for group in (operations.stores, operations.tools, operations.scheduled, operations.pages):
            with checks.step(f"{group.__name__}: finish"):
                group()
        escapes(checks, request, settings)
    finally:
        report: Report = {"checks": checks.rows, "writable": writable_mounts()}
        _ = (REPORT / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    return 0 if all(row["passed"] for row in checks.rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
