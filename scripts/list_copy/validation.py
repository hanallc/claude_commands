"""Run the validation table in a sealed copy and collect one result per operation."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.request
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from http.client import HTTPResponse
from pathlib import Path
from types import FrameType
from typing import TypedDict, cast
from uuid import uuid4

from scripts.lib import cancellation, conf
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.list_copy import manifest
from scripts.list_copy.box import CLOCK_OFFSET, INSTALLED, OUTBOX, REAL_CODE, REPORT, SEALED, SealedCopy, set_clock
from scripts.list_copy.inside import OutboxLine, PageServer, ScriptedRole, box_browser
from scripts.list_copy.proof import TYPE, Item, Page
from scripts.list_copy.validation_list import (
    FIRST, OPERATIONS, PRODUCER, SECOND, AnswerQuestion, FileQuestion, MoveUp, Operation, Press, Refusal, Tool,
)
from scripts.list_copy.validation_result import Names, NotBuilt, OperationResult, write_report
from scripts.list_copy.wait import Failed, wait_for
from scripts.production import list_records, queue_order, record_store, staff, the_list
from scripts.review_links import page_frame

START = datetime(2030, 1, 1, 12, tzinfo=UTC)


def clear_report(folder: Path) -> None:
    (folder / "report.json").unlink(missing_ok=True)


def validate(copy: SealedCopy, folder: Path) -> int:
    clear_report(folder)
    revision = subprocess.check_output(["git", "-C", str(copy.code), "rev-parse", "HEAD"], text=True).strip()
    command = copy.validation_command([str(REAL_CODE / "scripts/lib/py"), str(REAL_CODE / "scripts/list_copy/validation.py"),
                                       revision], START)
    limit = conf.read(manifest.CONFIG).number("validation.limit_seconds")
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, timeout=limit, check=False).returncode
    finally:
        report = copy.work / REPORT.name / "report.json"
        if report.exists():
            folder.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(folder / report.name, report.read_bytes())


def make_roles() -> dict[str, ScriptedRole]:
    members = staff.local_snapshot()
    parent = staff.ReportsTo(next(row.id for row in members.rows if row.kind == "showrunner"))
    producer = staff.native_id(str(uuid4()))
    rows = [staff.StaffRow(producer, "producer", PRODUCER, staff.STAFF_ROOT, current_session=producer)]
    for name in (FIRST, SECOND):
        identity = staff.native_id(str(uuid4()))
        rows.append(staff.StaffRow(identity, "unit", name, parent, current_session=identity,
                                   unit_type=staff.UnitDetails("direct")))
    path = staff.record_path()
    record = cast(staff.StaffRecord, json.loads(path.read_text(encoding="utf-8")))
    record["rows"].extend(row.to_json() for row in rows)
    _ = path.write_text(json.dumps(record), encoding="utf-8")
    return {row.name: ScriptedRole(row) for row in rows}


type Records = dict[str, dict[str, object]]


# Exclude process locks, admission leases, the count and review caches, and handoff index timestamps.
# Exclude the notices of the page server about documents that the copy does not hold. Each run makes them again at another time.
# Projections repeat the item. Keep a change marker for each projection.
SKIP_DIRECTORIES = {"counts", "review-folders", "admission", "question-locks", "investigation-locks", ".review-save-faults", "__pycache__"}


def item_file(path: Path) -> bool:
    return path.parent.name == "list" and path.suffix == ".md" and path.stem.startswith("L") and path.stem[1:].isdigit()


def record_fields(path: Path, content: bytes) -> dict[str, object]:
    if item_file(path):
        store = list_records.item_store(staff.StaffId(path.parent.parent.name))
        fields, body = store.parse_text(path.stem, content.decode())
        sections, log = list_records.item_sections(fields, body)
        values: dict[str, object] = dict(fields)
        if fields.get("proofs") and fields.get("item_type") in ("Investigation", "Proposal"):
            item = list_records.read_item(store, path.stem, fields, body)
            values["study_report_link"] = the_list.study_report_link(item)
        for key, text in zip(("next_step", "latest_status", "evidence", "done_when"), sections, strict=True):
            values[key] = text
        values["log"] = [cast(object, json.loads(line[2:])) if line.startswith("- {") else line
                         for line in log.splitlines()]
        return values
    if path.name == ".next-number":
        return {"next": int(content)}
    if path.suffix == ".json":
        data = cast(object, json.loads(content))
        return cast(dict[str, object], data) if isinstance(data, dict) else {"value": data}
    return {"text": content.decode()}


def record_name(path: Path, names: Names) -> str:
    if item_file(path):
        return names.items.get(int(path.stem[1:]), path.stem)
    if path.name == "queue.json":
        return f"{path.parent.name}/queue"
    if path.name == ".next-number" and path.parent == Path(staff.list_keeper_id()) / "list":
        return path.name
    return str(path)


@dataclass
class StoreSnapshot:
    root: Path
    stamps: dict[Path, record_store.FileStamp]

    @classmethod
    def capture(cls, root: Path) -> StoreSnapshot:
        def failed(error: OSError) -> None:
            raise error

        stamps: dict[Path, record_store.FileStamp] = {}
        for directory, folders, files in os.walk(root, onerror=failed):
            folders[:] = [name for name in folders if name not in SKIP_DIRECTORIES]
            for name in files:
                if name.endswith(".lock") or name == ".list-handoffs.stamps":
                    continue
                path = Path(directory) / name
                try:
                    status = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(status.st_mode):
                    stamps[path.relative_to(root)] = record_store.stat_stamp(status)
        return cls(root, stamps)

    def changed_paths(self, after: StoreSnapshot) -> list[Path]:
        return sorted(path for path in self.stamps.keys() | after.stamps.keys()
                      if self.stamps.get(path) != after.stamps.get(path))

    def preserve(self, current: StoreSnapshot) -> None:
        """Keep one baseline in the box. Copy only files that changed since the previous operation."""
        if not self.root.exists():
            _ = subprocess.run(["cp", "-a", "--reflink=auto", current.root, self.root], check=True)
        else:
            for relative in self.changed_paths(current):
                target = self.root / relative
                if relative in current.stamps:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    _ = shutil.copyfile(current.root / relative, target)
                else:
                    target.unlink(missing_ok=True)
        self.stamps = current.stamps

    def diff(self, after: StoreSnapshot, names: Names) -> Records:
        before_fields: Records = {}
        after_fields: Records = {}
        for path in self.changed_paths(after):
            old = (self.root / path).read_bytes() if path in self.stamps else None
            new = (after.root / path).read_bytes() if path in after.stamps else None
            if old == new:
                continue
            key = record_name(path, names)
            if path.parent.name == ".list-projection":
                after_fields[key] = {"changed": True}
                continue
            if old is not None:
                before_fields[key] = record_fields(path, old)
            if new is not None:
                after_fields[key] = record_fields(path, new)
        return changes(before_fields, after_fields, names)


def changes(before: Records, after: Records, names: Names) -> Records:
    changed: Records = {}
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name, {}), after.get(name, {})
        if old == new and name in before and name in after:
            continue
        fields = {key: new.get(key) for key in sorted(old.keys() | new.keys())
                  if key not in old or key not in new or old[key] != new[key]}
        if name == ".next-number" and isinstance(number := fields.get("next"), int) and number - 1 in names.items:
            fields["next"] = f"after {names.items[number - 1]}"
        if name == ".list-handoffs.json" and "rows" in fields:
            previous = cast(dict[str, object], old.get("rows", {}))
            current = cast(dict[str, object], new.get("rows", {}))
            fields["rows"] = {row: current.get(row) for row in sorted(previous.keys() | current.keys())
                              if row not in current or row not in previous or previous[row] != current[row]}
        changed[name] = fields
    return changed


def work_read(items: dict[str, Item], roles: dict[str, ScriptedRole]) -> dict[str, object]:
    members = staff.local_snapshot()
    saved = [item.record for item in items.values()]
    work: dict[str, object] = {}
    for name, role in roles.items():
        rows = the_list.owner_queue(role.row.id, saved, members)
        places = {row.item.id: row.place for row in rows}
        ordered = [row.item for row in rows]
        ordered.extend(item for item in saved if item.owner == role.row.id and item.id not in places)
        work[name] = [{"item": item.id, "state": item.state.name.lower(), "in_queue": item.id in places,
                       "place": places.get(item.id),
                       "row": NotBuilt("23"), "reason": NotBuilt("23")} for item in ordered]
    return work


class PageWords(TypedDict):
    badges: list[str]
    buttons: list[str]


PAGE_WORDS = """
const item = document.querySelector(arguments[0]);
const visible = selector => [...item.querySelectorAll(selector)]
  .filter(node => node.checkVisibility({visibilityProperty: true, opacityProperty: true}))
  .map(node => node.innerText.trim()).filter(Boolean);
return {
  badges: visible('.list-row [data-label="State"] > :is(.list-state, [data-new-answer])'),
  buttons: visible('button:is([name="action"], [data-work-item-toggle], [data-task-choice], [data-later-toggle])')
};
"""

# Install the observer once in each content process. Each new document reads the current offset.
BROWSER_CLOCK = r"""
const [offset, origin, install] = arguments;
Services.ppmm.sharedData.set("validation.clock", {offset, origin});
Services.ppmm.sharedData.flush();
if (install) {
  const source = `
    Services.obs.addObserver(function(win) {
      const clock = Services.cpmm.sharedData.get("validation.clock");
      if (!clock || win.document.nodePrincipal.originNoSuffix !== clock.origin) return;
      const sandbox = Cu.Sandbox(win.document.nodePrincipal, {sandboxPrototype: win, wantXrays: false});
      sandbox.offset = clock.offset;
      Cu.evalInSandbox(\`
        window.validationClockOffset = offset;
        window.Date = new Proxy(window.Date, {
          construct(target, args) { return new target(...(args.length ? args : [target.now() + window.validationClockOffset])); },
          apply(target) { return new target(target.now() + window.validationClockOffset).toString(); },
          get(target, key) { return key === 'now' ? () => target.now() + window.validationClockOffset : target[key]; }
        });
      \`, sandbox);
    }, "content-document-global-created");
  `;
  Services.ppmm.loadProcessScript("data:application/javascript," + encodeURIComponent(source), true);
}
"""

ACTION_RESULT = """
const item = document.querySelector(arguments[0]);
const pending = '[data-send-held], [data-send-pending], [data-sending]';
const notices = '[data-feedback-form] [data-send-status], [role="alert"], .action-failure';
let waiting = item && (item.matches(pending) || item.querySelector(pending));
const messages = [...(item?.querySelectorAll(notices) ?? []), ...document.querySelectorAll('[data-send-undo] > span')];
for (const node of messages) {
  if (!node.checkVisibility()) continue;
  const words = node.innerText.trim().replace(/^Too late to undo[.] /, '');
  if (!words || words === 'Saved.' || words === 'Sent.' || /^Sent to .+[.]$/.test(words)) continue;
  if (words === 'Sending.' || words === 'Saved. Delivery is pending.') waiting = true;
  else return 'error: ' + words;
}
return waiting ? 'waits' : 'applied';
"""

CURRENT_ITEM = """
const [selector, index, time, previous] = arguments;
if (document.querySelector('[data-studio-old]')) return false;
const item = document.querySelector(selector);
if (!item || !item.checkVisibility()) return false;
if (item.dataset.listCardVersion === previous && !item.dataset.detailRevision?.startsWith('action:')) return false;
const content = item.querySelector('[data-list-item-content]');
if (!content || !content.checkVisibility()) return false;
const stamp = item.querySelector('[data-log-index="' + index + '"] > time');
return stamp?.dateTime === time;
"""


@dataclass(frozen=True)
class BrowserStopped:
    """The next page needs a new browser and profile."""


class Pages:
    """Keep the browser for the run and one tab for the current operation."""

    def __init__(self, server: PageServer) -> None:
        self.server: PageServer = server
        self.session: ExitStack = ExitStack()
        self.tab: ExitStack = ExitStack()
        self.generation: int = 0
        self.current: str = ""
        self.versions: dict[str, tuple[str, str]] = {}
        self.tab_page: Page | BrowserStopped = BrowserStopped()
        config = conf.read("workflow")
        self.words: dict[str, dict[str, str]] = {}
        for key in config.keys():
            if key.endswith(".shown") and len(parts := key.split(".")) == 3:
                self.words.setdefault(parts[0], {})[config.text(key)] = parts[1]

    @property
    def page(self) -> Page:
        if isinstance(self.tab_page, BrowserStopped) or self.tab_page.browser.closed:
            self.generation += 1
            browser = self.session.enter_context(box_browser(SEALED / f"work/browser-{self.generation}"))
            self.tab_page = Page(browser, self.server)
        return self.tab_page

    def finish(self) -> None:
        self.current = ""
        self.tab.close()

    def close(self) -> None:
        try:
            self.finish()
        finally:
            self.session.close()
            self.tab_page = BrowserStopped()

    @contextmanager
    def active(self) -> Generator[None]:
        try:
            yield
        except Exception:
            self.close()
            raise

    def open_tab(self, fragment: str = "") -> None:
        install = isinstance(self.tab_page, BrowserStopped) or self.tab_page.browser.closed
        browser = self.page.browser
        _ = browser.command("Marionette:SetContext", {"value": "chrome"})
        offset = float(CLOCK_OFFSET.read_text(encoding="ascii")) * 1000
        _ = browser.script(BROWSER_CLOCK, [offset, self.server.address, install])
        _ = browser.command("Marionette:SetContext", {"value": "content"})
        # Studio serves a kept render to a navigation. A normal GET asks for a current render.
        url = self.server.address + "/console/studio.html"
        with cast(HTTPResponse, urllib.request.urlopen(url, timeout=manifest.read_proof().wait_seconds)) as response:
            _ = response.read()
        self.tab.enter_context(self.page.open(fragment))

    def navigate(self, item: Item) -> None:
        if self.current == item.key:
            offset = float(CLOCK_OFFSET.read_text(encoding="ascii")) * 1000
            _ = self.page.script("window.validationClockOffset = arguments[0];", offset)
            return
        fragment = page_frame.list_item_fragment(item.keeper, item.record.number)
        if self.current:
            _ = self.page.script("window.consoleNavigate(arguments[0]);", fragment)
        else:
            self.open_tab(fragment)
        self.current = item.key

    def move_up(self, item: Item, owner: staff.StaffId) -> dict[str, object]:
        with self.active():
            before = queue_order.read(owner)
            saved = item.record
            self.open_tab()
            self.page.press('[data-studio-view-button="org-chart"]')
            self.page.press(f'[data-org-person="{owner}"]')
            self.page.wait("The queue has no grip.", """
                const grip = document.querySelector(arguments[0]);
                if (!grip) return false;
                grip.focus();
                grip.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowUp', bubbles: true}));
                return true;
            """, f'[data-org-row="{item.identity}"] [data-org-grip]')
            order = "return [...document.querySelectorAll('[data-org-part=Queued] [data-org-row]')].map(row => row.dataset.orgRow);"
            immediate = self.page.script(order)
            wait_for("The queue order did not change.", lambda: queue_order.read(owner) != before)
            wait_for("The item did not save the move.", lambda: item.record != saved)
            later = self.page.script(order)
            self.finish()
            return {"immediate": immediate, "later": later}

    def file_question(self, recipient: staff.StaffId, words: str) -> dict[str, object]:
        with self.active():
            self.open_tab()
            self.page.press("[data-page-owner] [data-owner-new]")
            dialog = "#review-new-item"
            self.page.press(dialog + ' label[data-kind="question"]')
            self.page.press(dialog + f' label:has(input[name="recipient_id"][value="{recipient}"])')
            self.page.wait("The Question has no field.", TYPE, dialog + " textarea[name=words]", words)
            _ = self.page.script("""
                document.addEventListener('review-item-created', () => {window.validationFiled = true;}, {once:true});
            """)
            self.page.press(dialog + ' button[type="submit"]')
            status = """
                const error = document.querySelector('#review-new-item .new-item-error');
                if (error && !error.hidden && error.innerText.trim()) return 'error: ' + error.innerText.trim();
                return window.validationFiled ? 'applied' : 'waits';
            """
            result = self.action_result(status, dialog)
            self.finish()
            return result

    def open_item(self, item: Item) -> str:
        self.navigate(item)
        record = item.record
        index, event = next((i, change) for i, change in reversed(list(enumerate(record.log)))
                            if not list_records.is_page_request_receipt(change))
        stamp = event.time.isoformat()
        old_time, old_version = self.versions.get(item.key, ("", ""))
        selector = f'[data-list-item][data-key="{item.key}"]'
        self.page.wait("The page did not show the saved item revision.", CURRENT_ITEM,
                       selector, index, stamp, old_version if old_time != stamp else "")
        version = self.page.script("return document.querySelector(arguments[0]).dataset.listCardVersion;", selector)
        self.versions[item.key] = (stamp, str(version))
        return selector

    def read(self, item: Item) -> dict[str, object]:
        with self.active():
            selector = self.open_item(item)
            words = cast(PageWords, self.page.script(PAGE_WORDS, selector))
        state = ""
        marks: list[str] = []
        for word in words["badges"]:
            if word in self.words["states"]:
                state = self.words["states"][word]
            else:
                marks.append(self.words["marks"].get(word, f"shown: {word}"))
        buttons = [self.words["buttons"].get(word, f"shown: {word}") for word in words["buttons"]]
        return {"state": state, "marks": marks, "step": NotBuilt("21"), "buttons": buttons}

    def action_result(self, script: str, selector: str) -> dict[str, object]:
        immediate = self.page.script(script, selector)
        if immediate == "waits":
            try:
                self.page.wait("The action still waits.", "return (() => {" + script + "})() !== 'waits';", selector)
            except Failed as error:
                return {"immediate": immediate, "later": "waits", "failure": str(error)}
        later = self.page.script(script, selector)
        result = {"immediate": immediate, "later": later}
        if later != "applied":
            result["failure"] = str(later)
        return result

    def press(self, item: Item, action: Press) -> dict[str, object]:
        with self.active():
            selector = self.open_item(item)
            before = item.record
            self.page.press(f"{selector} {action.selector}")
            result = self.action_result(ACTION_RESULT, selector)
            if result["later"] == "applied":
                try:
                    wait_for("The page did not save the action.", lambda: item.record != before)
                except Failed as error:
                    result["failure"] = str(error)
            self.finish()
            return result


@contextmanager
def collect(part: str, failures: list[str]) -> Generator[None]:
    """Keep a failure in its operation. The other parts can still give results."""
    try:
        yield
    except Exception as error:
        failures.append(f"{part}: {error}")


def question_route(lines: list[OutboxLine]) -> tuple[str, ...]:
    """Read the address and reply reference from the producer's Studio message."""
    for line in lines:
        if line["program"] != "send":
            continue
        for word in (*line["arguments"], line["text"]):
            for message in word.splitlines():
                command = message.partition("change_page.py answer-question ")[2]
                if command:
                    fields = shlex.split(command.partition(" --text ")[0])
                    return ("--item", fields[fields.index("--item") + 1],
                            "--question", fields[fields.index("--question") + 1])
    raise Failed("Studio sent no reply command for the Question.")


class Validation:
    def __init__(self, roles: dict[str, ScriptedRole], pages: Pages) -> None:
        self.roles: dict[str, ScriptedRole] = roles
        self.pages: Pages = pages
        self.items: dict[str, Item] = {}
        self.names: Names = Names({}, {role.row.id: name for name, role in roles.items()}, START)
        self.names.roles[staff.list_keeper_id()] = "keeper"
        self.reply_arguments: tuple[str, ...] = ()
        self.baseline: StoreSnapshot = StoreSnapshot(SEALED / "work/before", {})

    def tool(self, action: Tool) -> None:
        if isinstance(action, AnswerQuestion):
            if not self.reply_arguments:
                raise Failed("The producer received no Question reply command.")
            command, *fields = action.arguments
            _ = self.roles[action.role].tool(command, *self.reply_arguments, *fields,
                                            program=INSTALLED / "scripts/review_links/change_page.py")
            return
        arguments = {name: str(role.row.id) for name, role in self.roles.items()}
        arguments.update({name: item.identity for name, item in self.items.items()})
        arguments.update({f"{name}:Delivered": f"{item.identity}:Delivered" for name, item in self.items.items()})
        _ = self.roles[action.role].tool(*(arguments.get(word, word) for word in action.arguments))

    def name_addition(self, operation: Operation, after: StoreSnapshot) -> None:
        if not isinstance(operation.action, FileQuestion) and (
                not isinstance(operation.action, Tool) or operation.action.arguments[0] != "add"):
            return
        folder = Path(staff.list_keeper_id()) / "list"
        added = [path for path in after.stamps.keys() - self.baseline.stamps.keys()
                 if path.parent == folder and item_file(path)]
        if added:
            path, = added
            name = operation.items[0]
            self.items[name] = Item(staff.StaffId(folder.parent.name), path.stem)
            self.names.items[int(path.stem[1:])] = name
            if isinstance(operation.action, FileQuestion):
                fields = record_fields(path, (after.root / path).read_bytes())
                registration = cast(list[object], json.loads(str(fields["question_registration"])))
                details = cast(dict[str, str], registration[2])
                self.names.questions[details["review_id"]] = name

    def run(self, operation: Operation, at: datetime) -> OperationResult:
        action = operation.action
        if isinstance(action, NotBuilt):
            return OperationResult(operation.name, action, [], {}, {})
        refusal = ""
        failures: list[str] = []
        self.names.operation(operation.name, at)
        pages: dict[str, object] = {}
        changed: Records = {}
        records: object = {}
        sent: object = []
        work: object = {}
        ready = False
        outbox = REPORT.parent / OUTBOX.name
        cursor = -1
        if not isinstance(action, Press):
            with collect("pages", failures):
                self.pages.finish()
        with collect("records", failures):
            self.baseline.preserve(StoreSnapshot.capture(record_store.state_root()))
            ready = True
        with collect("outbox", failures):
            cursor = outbox.stat().st_size
        with collect("action", failures):
            set_clock(CLOCK_OFFSET, at)
            if isinstance(action, (Press, MoveUp, FileQuestion)):
                if isinstance(action, FileQuestion):
                    outcome = self.pages.file_question(self.roles[action.recipient].row.id, action.words)
                elif isinstance(action, MoveUp):
                    outcome = self.pages.move_up(self.items[operation.items[0]], self.roles[action.owner].row.id)
                else:
                    outcome = self.pages.press(self.items[operation.items[0]], action)
                if "failure" in outcome:
                    failures.append(f"action: {outcome.pop('failure')}")
                pages["action"] = self.names.normalize(outcome)
            elif isinstance(action, Refusal):
                try:
                    self.tool(action)
                except RuntimeError as error:
                    if str(error) != f"the_list.py {action.arguments[0]} ended with 1: stderr: {action.reason}":
                        raise
                    refusal = str(self.names.normalize(str(error)))
                else:
                    raise Failed(f"The tool accepted the action. Expected refusal {action.reason!r}.")
            else:
                self.tool(action)
        if ready:
            with collect("records", failures):
                after = StoreSnapshot.capture(record_store.state_root())
                self.name_addition(operation, after)
                changed = self.baseline.diff(after, self.names)
                if refusal and changed:
                    failures.append("The refused action changed a record.")
                records = self.names.normalize(changed)
        if cursor >= 0:
            with collect("outbox", failures), outbox.open("rb") as stream:
                _ = stream.seek(cursor)
                lines = [cast(OutboxLine, json.loads(line)) for line in stream]
                if isinstance(action, FileQuestion):
                    self.reply_arguments = question_route(lines)
                sent = self.names.normalize(lines)
        with collect("work", failures):
            work = self.names.normalize(work_read(self.items, self.roles))
        for name, item in self.items.items():
            if name in changed:
                with collect(f"pages.{name}", failures):
                    pages[name] = self.names.normalize(self.pages.read(item))
        return OperationResult(operation.name, records, sent, work, pages,
                               tuple(str(self.names.normalize(error)) for error in failures), refusal)


class OperationTimeout(BaseException):
    """Stop the operation even inside a result collector."""


def operation_timeout(number: int, frame: FrameType | None) -> None:
    del number, frame
    cancellation.stop(OperationTimeout())


def main(revision: str) -> int:
    results: list[OperationResult] = []
    set_clock(CLOCK_OFFSET, START)
    roles = make_roles()
    _ = the_list.refresh_list_projections()
    with PageServer() as server, ExitStack() as resources:
        pages = Pages(server)
        _ = resources.callback(pages.close)
        validation = Validation(roles, pages)
        faults = record_store.state_root() / ".review-save-faults/state.json"
        if faults.is_file():
            state = cast(dict[str, dict[str, dict[str, str]]], json.loads(faults.read_text(encoding="utf-8")))
            validation.names.copied_faults.update(fault["generation"] for fault in state["faults"].values())
        keeper = staff.list_keeper_id()
        with cancellation.deferred_stops():
            for row in staff.local_snapshot().rows:
                cancellation.check()
                if row.id == keeper:
                    validation.names.roles[row.current_session] = "keeper"
            limit = conf.read(manifest.CONFIG).whole("validation.operation_seconds")
            _ = signal.signal(signal.SIGALRM, operation_timeout)
            for index, operation in enumerate(OPERATIONS):
                cancellation.check()
                start = time.monotonic()
                _ = signal.alarm(limit)
                try:
                    try:
                        result = cancellation.interruptible(
                            partial(validation.run, operation, START + timedelta(hours=index)))
                    finally:
                        _ = signal.alarm(0)
                    cancellation.check()
                except OperationTimeout:
                    pages.close()
                    result = OperationResult(operation.name, {}, [], {}, {}, (f"Operation exceeded {limit} seconds.",))
                results.append(result)
                for failure in result.failures:
                    print(f"{operation.name}: {failure}", file=sys.stderr)
                if not isinstance(operation.action, NotBuilt):
                    write_report(REPORT, revision, results)
                    print(f"{operation.name} {time.monotonic() - start:.1f}s", flush=True)
        write_report(REPORT, revision, results)
    return int(any(result.failures for result in results))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
