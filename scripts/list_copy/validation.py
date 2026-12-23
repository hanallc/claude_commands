"""Run the validation table in a sealed copy and collect one result per operation."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from scripts.lib import conf
from scripts.list_copy import manifest
from scripts.list_copy.box import CLOCK_OFFSET, OUTBOX, REAL_CODE, REPORT, SEALED, SealedCopy, set_clock
from scripts.list_copy.inside import PageServer, ScriptedRole, box_browser
from scripts.list_copy.proof import Failed, Item, Page
from scripts.list_copy.validation_list import FIRST, OPERATIONS, PRODUCER, SECOND, Operation, Press, Tool
from scripts.list_copy.validation_result import Names, NotBuilt, OperationResult, write_report
from scripts.production import list_records, record_store, staff, the_list
from scripts.review_links import page_frame

START = datetime(2030, 1, 1, 12, tzinfo=UTC)


def clear_report(folder: Path) -> None:
    (folder / "report.json").unlink(missing_ok=True)


def validate(copy: SealedCopy, folder: Path) -> int:
    clear_report(folder)
    revision = subprocess.check_output(["git", "-C", str(copy.code), "rev-parse", "HEAD"], text=True).strip()
    command = copy.validation_command([str(REAL_CODE / "scripts/lib/py"), str(REAL_CODE / "scripts/list_copy/validation.py"),
                                       revision], START)
    result = subprocess.run(command, stdin=subprocess.DEVNULL, timeout=manifest.read_proof().limit_seconds, check=False)
    report = copy.work / REPORT.name / "report.json"
    if report.exists():
        folder.mkdir(parents=True, exist_ok=True)
        _ = shutil.copyfile(report, folder / report.name)
    return result.returncode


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
        for proof in cast(list[dict[str, str]], json.loads(fields.get("proofs", "[]"))):
            shown = the_list.delivered_when(datetime.fromisoformat(proof["time"]))
            sections[1] = sections[1].replace(shown, proof["time"])
            log = log.replace(shown, proof["time"])
        values: dict[str, object] = dict(fields)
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
        work[name] = [{"item": item.id, "state": item.state.name.lower(), "place": places.get(item.id),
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
  badges: visible('.list-row [data-label="State"] > .list-state'),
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
        window.Date = new Proxy(window.Date, {
          construct(target, args) { return new target(...(args.length ? args : [target.now() + offset])); },
          apply(target) { return new target(target.now() + offset).toString(); },
          get(target, key) { return key === 'now' ? () => target.now() + offset : target[key]; }
        });
      \`, sandbox);
    }, "content-document-global-created");
  `;
  Services.ppmm.loadProcessScript("data:application/javascript," + encodeURIComponent(source), true);
}
"""

ACTION_RESULT = """
const item = document.querySelector(arguments[0]);
if (!item) return 'applied';
const notices = '[data-send-status], [role="alert"], [data-feedback-notice], .action-failure';
if ([...item.querySelectorAll(notices)].some(node => !node.hidden && node.textContent.trim())) return 'error';
const pending = '[data-send-held], [data-send-pending], [data-sending]';
if (item.matches(pending) || item.querySelector(pending)) return 'waits';
return 'applied';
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

    def navigate(self, item: Item) -> None:
        if self.current == item.key:
            return
        fragment = page_frame.list_item_fragment(item.keeper, item.record.number)
        if self.current:
            _ = self.page.script("window.consoleNavigate(arguments[0]);", fragment)
        else:
            install = isinstance(self.tab_page, BrowserStopped) or self.tab_page.browser.closed
            browser = self.page.browser
            _ = browser.command("Marionette:SetContext", {"value": "chrome"})
            offset = float(CLOCK_OFFSET.read_text(encoding="ascii")) * 1000
            _ = browser.script(BROWSER_CLOCK, [offset, self.server.address, install])
            _ = browser.command("Marionette:SetContext", {"value": "content"})
            self.tab.enter_context(self.page.open(fragment))
        self.current = item.key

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
            if self.current == item.key and self.page.script(
                    "return !document.querySelector(arguments[0]);", f'[data-list-item][data-key="{item.key}"]'):
                return {"visible": False}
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

    def press(self, item: Item, action: Press) -> dict[str, object]:
        with self.active():
            selector = self.open_item(item)
            self.page.press(f"{selector} {action.selector}")
            immediate = self.page.script(ACTION_RESULT, selector)
            if immediate == "waits":
                try:
                    self.page.wait("The action still waits.", "return (() => {" + ACTION_RESULT + "})() !== 'waits';", selector)
                except Failed:
                    return {"immediate": immediate, "later": "waits"}
            return {"immediate": immediate, "later": self.page.script(ACTION_RESULT, selector)}


@contextmanager
def collect(part: str, failures: list[str]) -> Generator[None]:
    """Keep a failure in its operation. The other parts can still give results."""
    try:
        yield
    except Exception as error:
        failures.append(f"{part}: {error}")


class Validation:
    def __init__(self, roles: dict[str, ScriptedRole], pages: Pages) -> None:
        self.roles: dict[str, ScriptedRole] = roles
        self.pages: Pages = pages
        self.items: dict[str, Item] = {}
        self.names: Names = Names({}, {role.row.id: name for name, role in roles.items()}, START)
        self.names.roles[staff.list_keeper_id()] = "keeper"
        self.baseline: StoreSnapshot = StoreSnapshot(SEALED / "work/before", {})

    def tool(self, action: Tool) -> None:
        arguments = {name: str(role.row.id) for name, role in self.roles.items()}
        arguments.update({name: item.identity for name, item in self.items.items()})
        _ = self.roles[action.role].tool(*(arguments.get(word, word) for word in action.arguments))

    def name_addition(self, operation: Operation, after: StoreSnapshot) -> None:
        if not isinstance(operation.action, Tool) or operation.action.arguments[0] != "add":
            return
        folder = Path(staff.list_keeper_id()) / "list"
        added = [path for path in after.stamps.keys() - self.baseline.stamps.keys()
                 if path.parent == folder and item_file(path)]
        if added:
            path, = added
            name = operation.items[0]
            self.items[name] = Item(staff.StaffId(folder.parent.name), path.stem)
            self.names.items[int(path.stem[1:])] = name

    def run(self, operation: Operation, at: datetime) -> OperationResult:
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
        with collect("records", failures):
            self.baseline.preserve(StoreSnapshot.capture(record_store.state_root()))
            ready = True
        with collect("outbox", failures):
            cursor = outbox.stat().st_size
        with collect("action", failures):
            set_clock(CLOCK_OFFSET, at)
            if isinstance(operation.action, Tool):
                self.tool(operation.action)
            else:
                pages["action"] = self.pages.press(self.items[operation.items[0]], operation.action)
        if ready:
            with collect("records", failures):
                after = StoreSnapshot.capture(record_store.state_root())
                self.name_addition(operation, after)
                changed = self.baseline.diff(after, self.names)
                records = self.names.normalize(changed)
        if cursor >= 0:
            with collect("outbox", failures), outbox.open("rb") as stream:
                _ = stream.seek(cursor)
                sent = self.names.normalize([cast(object, json.loads(line)) for line in stream])
        with collect("work", failures):
            work = self.names.normalize(work_read(self.items, self.roles))
        for name, item in self.items.items():
            if name in changed or name in operation.items:
                with collect(f"pages.{name}", failures):
                    pages[name] = self.names.normalize(self.pages.read(item))
        with collect("pages", failures):
            self.pages.finish()
        return OperationResult(operation.name, records, sent, work, pages,
                               tuple(str(self.names.normalize(error)) for error in failures))


def main(revision: str) -> int:
    results: list[OperationResult] = []
    set_clock(CLOCK_OFFSET, START)
    roles = make_roles()
    _ = the_list.refresh_list_projections()
    with PageServer() as server, ExitStack() as resources:
        pages = Pages(server)
        _ = resources.callback(pages.close)
        validation = Validation(roles, pages)
        for index, operation in enumerate(OPERATIONS):
            result = validation.run(operation, START + timedelta(hours=index))
            results.append(result)
            for failure in result.failures:
                print(f"{operation.name}: {failure}", file=sys.stderr)
            write_report(REPORT, revision, results)
    return int(any(result.failures for result in results))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
