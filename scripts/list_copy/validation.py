"""Run the validation table in a sealed copy and collect one result per operation."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from functools import partial
from http.client import HTTPResponse
from pathlib import Path
from types import FrameType
from typing import TypedDict, cast
from urllib.parse import urlencode
from uuid import uuid4

from scripts.direct import plan_sequence
from scripts.lib import cancellation, conf
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.user_zone import user_zone
from scripts.list_copy import manifest
from scripts.list_copy.box import (
    CLOCK_OFFSET, INSTALLED, OUTBOX, REAL_CODE, REPORT, SEALED, SealedCopy, same_start, set_clock,
)
from scripts.list_copy.compare_rules import late_recipient
from scripts.list_copy.inside import (
    OutboxLine, PageServer, ScriptedRole, ToolStart, box_browser, sends_with, start_together, start_tool,
)
from scripts.list_copy.proof import TYPE, Item, Page
from scripts.list_copy.validation_actions import (
    KEEPER, PRODUCER, AnswerQuestion, BrokenWrite, Click, FailedSend, FileQuestion, MoveUp, OldStep, Operation, Part,
    Press, Refusal, RestartPages, RestoreFile, Together, Tool, Type, WriteFile,
)
from scripts.list_copy.validation_list import PARTS
from scripts.list_copy.validation_result import (
    Names, NotBuilt, OperationResult, PartResult, item_numbers, read_report, write_joined_report, write_report,
)
from scripts.list_copy.wait import Failed, wait_for
from scripts.production import (
    list_records, list_settings, owner_work, plan_document, plan_press, queue_order, readiness, record_store, staff,
    the_list, workflow_scan_job,
)
from scripts.production.work_read import WorkRow, prepare
from scripts.review_links import (
    change_page, image_store, list_page, page_frame, review_link, review_submissions, staff_names, workflow_page,
)

START = datetime(2030, 1, 1, 12, tzinfo=UTC)
ALL_PARTS = "all"
PART_NAMES = (ALL_PARTS, *(part.name for part in PARTS))
ALL_OPERATIONS = 0


def clear_report(folder: Path) -> None:
    (folder / "report.json").unlink(missing_ok=True)


@dataclass(frozen=True)
class PartRun:
    """One part that runs in its own copy."""
    part: Part
    expected: int
    copy: SealedCopy
    process: subprocess.Popen[bytes]
    start: float

    def result(self) -> PartResult:
        """Wait for the end of the part. Its report holds the operations that are complete."""
        exit_code = self.process.wait()
        return PartResult(self.part.name, exit_code, self.expected, time.monotonic() - self.start,
                          read_report(self.copy.work / REPORT.name))


@contextmanager
def part_run(copy: SealedCopy, part: Part, revision: str, first: int) -> Generator[PartRun]:
    """Start one part from the starting records of `copy`. Stop it and remove its own copy at the end of the block."""
    with same_start(copy) as own:
        command = own.validation_command([
            str(REAL_CODE / "scripts/lib/py"), str(REAL_CODE / "scripts/list_copy/validation.py"),
            revision, "--part", part.name, "--first", str(first)], START)
        with subprocess.Popen(command, stdin=subprocess.DEVNULL) as process:
            try:
                yield PartRun(part, len(first_operations(part, first)), own, process, time.monotonic())
            finally:
                process.kill()


def save_parts(folder: Path, revision: str, parts: Sequence[Part], waiting: Sequence[PartRun],
               ended: dict[str, PartResult]) -> list[PartResult]:
    """End the parts that still run. Save the complete operations of each part in one report."""
    for run in waiting:
        if run.part.name not in ended:
            run.process.kill()
            ended[run.part.name] = run.result()
    results = [ended[entry.name] for entry in parts if entry.name in ended]
    write_joined_report(folder, revision, results)
    return results


def validate(copy: SealedCopy, folder: Path, part: str = ALL_PARTS, first: int = ALL_OPERATIONS) -> int:
    """Run the parts at the same time, each on its own copy of an unused copy, and save one report.

    The result is 0 when each part is complete and no operation failed.
    """
    clear_report(folder)
    revision = subprocess.check_output(["git", "-C", str(copy.code), "rev-parse", "HEAD"], text=True).strip()
    parts = selected_parts(part)
    limit = conf.read(manifest.CONFIG).number("validation.limit_seconds")
    ended: dict[str, PartResult] = {}
    with ExitStack() as cleanup:
        waiting: list[tuple[PartRun, ExitStack]] = []
        try:
            with cancellation.deferred_stops():
                for entry in parts:
                    cancellation.check()
                    resources = cleanup.enter_context(ExitStack())
                    start = partial(resources.enter_context, part_run(copy, entry, revision, first))
                    waiting.append((cancellation.interruptible(start), resources))
                deadline = time.monotonic() + limit
                while waiting and time.monotonic() < deadline:
                    cancellation.check()
                    for run, resources in [entry for entry in waiting if entry[0].process.poll() is not None]:
                        cancellation.check()
                        ended[run.part.name] = run.result()
                        resources.close()
                        waiting.remove((run, resources))
                    cancellation.interruptible(partial(time.sleep, 0.2))
            if waiting:
                print(f"The time limit of {limit:g} seconds ended the run.", file=sys.stderr)
        finally:
            # A stop keeps the complete operations of each part. A stop during the save takes effect after it.
            with cancellation.deferred_stops():
                results = save_parts(folder, revision, parts, [run for run, _ in waiting], ended)
    for result in results:
        words = f"{result.name}: {result.count} of {result.expected_count} operations in {result.seconds:.0f}s"
        if result.exit_code or result.incomplete:
            print(f"RED {words}, exit code {result.exit_code}", file=sys.stderr)
        else:
            print(words)
    return next((result.exit_code for result in results if result.exit_code),
                int(any(result.incomplete for result in results)))


def make_roles(units: Sequence[str]) -> dict[str, ScriptedRole]:
    """Add the producer and the test units to the staff file of the copy. The keeper of the List exists already."""
    members = staff.local_snapshot()
    parent = staff.ReportsTo(next(row.id for row in members.rows if row.kind == "showrunner"))
    producer = staff.native_id(str(uuid4()))
    rows = [staff.StaffRow(producer, "producer", PRODUCER, staff.STAFF_ROOT, current_session=producer)]
    for name in units:
        identity = staff.native_id(str(uuid4()))
        rows.append(staff.StaffRow(identity, "unit", name, parent, current_session=identity,
                                   unit_type=staff.UnitDetails("direct")))
    path = staff.record_path()
    record = cast(staff.StaffRecord, json.loads(path.read_text(encoding="utf-8")))
    record["rows"].extend(row.to_json() for row in rows)
    _ = path.write_text(json.dumps(record), encoding="utf-8")
    keeper = record_store.list_keeper_row(conf.read("console"), members)
    return {**{row.name: ScriptedRole(row) for row in rows}, KEEPER: ScriptedRole(keeper)}


PLACEHOLDER = re.compile(r"\{\{|\}\}|\{(?P<form>\w+)(?::(?P<value>[^{}]*))?\}|[{}]")
PERIOD = re.compile(r"(?P<sign>[+-])(?P<count>\d+)(?P<unit>[mhd])")
# The List form and the page form of the command that answers a Question. The operation gives its own text.
REPLY_COMMAND = re.compile(
    r"~/\.claude/(?P<words>scripts/(?:production/the_list\.py answer|review_links/change_page\.py answer-question) .+?) --text ")
UNITS = {"m": timedelta(minutes=1), "h": timedelta(hours=1), "d": timedelta(days=1)}
FILES = "work/files"


@dataclass(frozen=True)
class Placeholders:
    """Put the values of one operation in its arguments, paths, texts and selectors."""
    items: Mapping[str, Item]
    roles: Mapping[str, ScriptedRole]
    at: datetime
    run: str
    # The run ID of each earlier operation. A pair of starts has the ID of the start that won.
    runs: Mapping[str, str]

    def value(self, match: re.Match[str]) -> str:
        if match[0] in ("{{", "}}"):
            return match[0][0]
        name = match["value"] or ""
        match match["form"], name:
            case "item", _ if name in self.items:
                return self.items[name].identity
            case "number", _ if name in self.items:
                return self.items[name].identity.removeprefix("L")
            case "record", _ if name in self.items:
                return str(self.items[name].path)
            case "role", _ if name in self.roles:
                return str(self.roles[name].row.id)
            case "file", _ if name:
                return str(SEALED / FILES / name)
            case "at", _ if period := PERIOD.fullmatch(name):
                delay = int(period["count"]) * UNITS[period["unit"]]
                return (self.at + delay if period["sign"] == "+" else self.at - delay).isoformat()
            case "run", "":
                return self.run
            case "run", _ if name in self.runs:
                return self.runs[name]
            case _:
                raise Failed(f"The placeholder {match[0]!r} has no value.")

    def text(self, text: str) -> str:
        return PLACEHOLDER.sub(self.value, text)

    def path(self, path: str) -> Path:
        return Path(self.text(path)).expanduser()

    def word(self, word: str) -> str:
        if word in self.items:
            return self.items[word].identity
        if word in self.roles:
            return str(self.roles[word].row.id)
        name, separator, condition = word.partition(":")
        if separator and condition == list_records.AFTER_CONDITION and name in self.items:
            return f"{self.items[name].identity}:{condition}"
        return self.text(word)

    def arguments(self, tool: Tool) -> tuple[str, ...]:
        """Keep a plain command name. It can be equal to an item name."""
        command, *words = tool.arguments
        return (self.text(command), *map(self.word, words))

    def press(self, action: Press) -> Press:
        steps = tuple(Click(self.text(step.selector)) if isinstance(step, Click)
                      else Type(self.text(step.selector), self.text(step.words)) for step in action.before)
        return Press(self.text(action.selector), steps, self.text(action.page), action.sends)


type Records = dict[str, dict[str, object]]
PROJECTION_CHANGED: dict[str, object] = {"changed": True}


def without_projections(changed: Records) -> Records:
    """Leave out the projections. A projection repeats an item, and the page server can write it at any time."""
    return {name: fields for name, fields in changed.items() if fields != PROJECTION_CHANGED}


# The page server writes this file in the root of the state folder at each start, with a clock value.
SERVER_START_FILE = Path("review-reply-proofs-moved.json")
PLAN_TEXTS = "approved-plans/*.md"
# Exclude process locks, admission leases, the count and review caches, handoff index timestamps and SERVER_START_FILE.
# Exclude PLAN_TEXTS. A page view can write the text of a Plan at any time. The JSON file of the press holds its revision.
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
        try:
            data = cast(object, json.loads(content))
        except json.JSONDecodeError:
            # An operation can write a damaged record.
            return {"text": content.decode()}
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
                if path.relative_to(root) == SERVER_START_FILE or path.match(PLAN_TEXTS):
                    continue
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
                after_fields[key] = PROJECTION_CHANGED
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


NO_PLACE = "no place"


def reason_words(reasons: Sequence[readiness.Reason]) -> list[str]:
    """Keep the full time of a "not before" reason, so that the report can name it."""
    return [f"Not before {reason.local_time.astimezone(UTC).isoformat()}" if isinstance(reason, readiness.NotBefore)
            else reason.text for reason in reasons]


def visible_row(row: WorkRow[list_records.ListSummary], *, ordered: bool) -> dict[str, object]:
    return {"item": row.item.id, "state": row.state.name.lower(), "case": row.case.name.lower(), "visible": True,
            "place": row.place if ordered and isinstance(row.place, int) else NO_PLACE,
            "reasons": reason_words(row.reasons), "may": owner_work.action_text(row)}


def hidden_rows(records: Sequence[list_records.ListItem], shown: Collection[str]
                ) -> Generator[tuple[list_records.ItemOwner, dict[str, object]]]:
    """Give the items that the work read of each owner leaves out."""
    work = prepare(records)
    for record in records:
        if record.id in shown:
            continue
        result = (readiness.readiness(record, work.states, work.after, record.not_before, the_list.now(), user_zone())
                  if record.state is list_records.ItemState.QUEUED
                  and list_records.item_type(record) is not list_records.ItemType.PLAN else readiness.Ready())
        reasons = reason_words(result.reasons) if isinstance(result, readiness.NotReady) else []
        yield record.owner, {"item": record.id, "state": work.states[record.number].name.lower(), "case": "no case",
                             "visible": False, "place": NO_PLACE, "reasons": reasons, "may": "nothing"}


def work_read(items: Mapping[str, Item], roles: Mapping[str, ScriptedRole], owners: Collection[str]
              ) -> dict[str, object]:
    """Read the work of all test roles one time. Give the rows of these owners, with the items that the read hides."""
    names = {role.row.id: name for name, role in roles.items()}
    found = owner_work.read_many(tuple(role.row.id for name, role in roles.items() if name != KEEPER)).by_owner
    records = [item.record for item in items.values() if item.path.exists()]
    keys = {item.key for item in items.values()}
    work: dict[str, list[dict[str, object]]] = {name: [] for name in owners}
    shown: set[str] = set()
    for owner in owners:
        result = found[roles[owner].row.id]
        ordered = not isinstance(result, owner_work.UnreadableOrder)
        rows = result.rows if isinstance(result, owner_work.UnreadableOrder) else result
        for row in rows:
            if row.item.key in keys:
                shown.add(row.item.id)
                work[owner].append(visible_row(row, ordered=ordered))
    for owner, row in hidden_rows(records, shown):
        name = "no owner" if isinstance(owner, list_records.UnassignedOwner) else names.get(owner, str(owner))
        work.setdefault(name, []).append(row)
    return dict(work)


class PageWords(TypedDict):
    badges: list[str]
    steps: list[str]
    plan_count: list[str]
    readiness: list[str]
    description: str
    buttons: list[str]


PAGE_WORDS = """
const item = document.querySelector(arguments[0]);
const visible = selector => [...item.querySelectorAll(selector)]
  .filter(node => node.checkVisibility({visibilityProperty: true, opacityProperty: true}))
  .map(node => node.innerText.trim()).filter(Boolean);
return {
  badges: visible('.list-row [data-label="State"] > :is(.list-state, [data-new-answer])'),
  steps: visible('.list-row [data-label="State"] > [data-item-step]'),
  readiness: visible('.list-row [data-list-readiness]'),
  description: arguments[1] ? visible('[data-description-text]').join('\\n') : '',
  plan_count: visible('.list-row [data-plan-count]'),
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
const notices = '[data-feedback-form] [data-send-status], [data-image-status], [role="alert"], .action-failure';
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

# A fault reached the page when a notice names a problem or a waiting delivery.
FAULT_SHOWN = """
const item = document.querySelector(arguments[0]);
const notices = '[data-feedback-form] [data-send-status], [data-image-status], [role="alert"], .action-failure';
return [...(item?.querySelectorAll(notices) ?? []), ...document.querySelectorAll('[data-send-undo] > span')]
  .filter(node => node.checkVisibility()).map(node => node.innerText.trim())
  .some(words => words && !['Saved.', 'Sent.', 'Sending.'].includes(words) && !/^Sent to .+[.]$/.test(words));
"""

# The server names a Plan press that it cannot save in its log. The page still shows that the action waits.
PLAN_FAULT = b"review-links Plan "

WORKFLOW_PAGE = """
const words = selector => [...document.querySelectorAll(selector)].map(node => node.textContent.trim());
return {lane: words('#lane [data-at], #lane .nm'), chart: words('#chart .node')};
"""

CURRENT_ITEM = """
const [selector, index, time, previous] = arguments;
if (document.querySelector('[data-studio-old]')) return false;
const item = document.querySelector(selector);
if (!item || !item.checkVisibility()) return false;
if (item.dataset.listCardVersion === previous && !item.dataset.detailRevision?.startsWith('action:')) return false;
// Studio can first show a kept copy of the item. It then replaces the copy, or removes this mark if the copy is current.
if (item.querySelector('[data-old-detail]')) return false;
const content = item.querySelector('[data-list-item-content]');
if (!content || !content.checkVisibility()) return false;
const stamp = item.querySelector('[data-log-index="' + index + '"] > time');
return stamp?.dateTime === time;
"""


NO_EFFECT = "The fault had no effect on the action."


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
        # The record and the card version of the last page read of each item.
        self.versions: dict[str, tuple[list_records.ListItem, str]] = {}
        self.tab_page: Page | BrowserStopped = BrowserStopped()
        self.words: dict[str, dict[str, str]] = {}
        self.read_words()

    @property
    def page(self) -> Page:
        if isinstance(self.tab_page, BrowserStopped) or self.tab_page.browser.closed:
            self.generation += 1
            browser = self.session.enter_context(box_browser(SEALED / f"work/browser-{self.generation}"))
            # One command can be slow on a busy machine.
            browser.connection.settimeout(manifest.wait_seconds())
            self.tab_page = Page(browser, self.server)
        return self.tab_page

    def read_words(self) -> None:
        """Read the shown words. A key that the file does not have keeps its value from the repository."""
        settings = conf.read(conf.repository_root() / "config/workflow.conf").values()
        settings.update((key, word) for key, word in conf.read("workflow").values().items() if word)
        self.words = {}
        for key, word in settings.items():
            if key.endswith(".shown") and len(parts := key.split(".")) == 3:
                self.words.setdefault(parts[0], {})[word] = parts[1]

    def finish(self) -> None:
        self.current = ""
        self.tab.close()

    def restart(self) -> None:
        self.finish()
        self.server.stop()
        self.server.start()

    def close(self) -> None:
        """Stop the browser. The tab sends no command, because the browser can be silent after a time-out."""
        with cancellation.deferred_stops():
            self.current = ""
            try:
                _ = self.tab.__exit__(GeneratorExit, GeneratorExit(), None)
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

    def open_tab(self, page: str = "") -> None:
        """Open an address of the server that starts with "/", or a fragment of Studio."""
        address = self.server.address + (page if page.startswith("/") else "/console/studio.html" + page)
        install = isinstance(self.tab_page, BrowserStopped) or self.tab_page.browser.closed
        browser = self.page.browser
        _ = browser.command("Marionette:SetContext", {"value": "chrome"})
        offset = float(CLOCK_OFFSET.read_text(encoding="ascii")) * 1000
        _ = browser.script(BROWSER_CLOCK, [offset, self.server.address, install])
        _ = browser.command("Marionette:SetContext", {"value": "content"})
        # Studio serves a kept render to a navigation. A normal GET asks for a current render.
        with cast(HTTPResponse, urllib.request.urlopen(address, timeout=manifest.wait_seconds())) as response:
            _ = response.read()
        self.tab.enter_context(self.page.tab(address, 1440))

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
            # Without a ready screenshot, the saved Question depends on the speed of the capture.
            shown = "return !!document.querySelector(arguments[0]);"
            fallback = dialog + " [data-fallback]:not([hidden])"
            no_screenshot = "The dialog made no screenshot."
            self.page.wait(no_screenshot, shown,
                           f"{dialog} [data-capture-slot]:not([hidden]) [data-shot]:not([hidden]), {fallback}")
            if self.page.script(shown, fallback):
                raise Failed(no_screenshot)
            self.page.press(dialog + ' button[type="submit"]')
            status = """
                const error = document.querySelector('#review-new-item .new-item-error');
                if (error && !error.hidden && error.innerText.trim()) return 'error: ' + error.innerText.trim();
                return window.validationFiled ? 'applied' : 'waits';
            """
            result = self.action_result(status, dialog)
            self.finish()
            return result

    def open_item(self, item: Item, *, timed: bool = False) -> str:
        if timed:
            # Studio can reuse a page when only the clock changes. Each timed row has a different item or owner.
            self.finish()
            query = urlencode({"key": item.key, "owner": item.record.owner})
            self.open_tab("?" + query + page_frame.list_item_fragment(item.keeper, item.record.number))
            self.current = item.key
        else:
            self.navigate(item)
        record = item.record
        index = last_shown_entry(item.keeper, record)
        stamp = record.log[index].time.isoformat()
        # Not each log entry has a row. A new card version proves that the page read the changed record.
        old_record, old_version = self.versions.get(item.key, (record, ""))
        selector = f'[data-list-item][data-key="{item.key}"]'
        self.page.wait("The page did not show the saved item revision.", CURRENT_ITEM,
                       selector, index, stamp, old_version if old_record != record else "")
        version = self.page.script("return document.querySelector(arguments[0]).dataset.listCardVersion;", selector)
        self.versions[item.key] = (record, str(version))
        return selector

    def read(self, item: Item, *, operation: str = "") -> dict[str, object]:
        with self.active():
            timed = operation in ("readiness.not_before.passed", "wake.3", "wake.10.failed")
            selector = self.open_item(item, timed=timed)
            description = operation == "workflow.description"
            words = cast(PageWords, self.page.script(PAGE_WORDS, selector, description))
        state = ""
        marks: list[str] = []
        for word in words["badges"]:
            if word in self.words["states"]:
                state = self.words["states"][word]
            else:
                marks.append(self.words["marks"].get(word, f"shown: {word}"))
        buttons = [self.words["buttons"].get(word, f"shown: {word}") for word in words["buttons"]]
        steps = [self.words["steps"].get(word, f"shown: {word}") for word in words["steps"]]
        shown: dict[str, object] = {"state": state, "marks": marks, "step": ", ".join(steps) or "no step",
                                    "buttons": buttons}
        if words["readiness"]:
            # The work row holds the full time. Keep the reason independent of the local clock.
            shown["readiness"] = re.sub(r"Not before [^,]+", "Not before", ", ".join(words["readiness"]))
        if description:
            shown["description"] = words["description"]
        if words["plan_count"]:
            shown["plan_count"] = words["plan_count"]
        return shown

    def workflow(self) -> object:
        """Read the words of the workflow page after a change of its configuration."""
        word = conf.read("workflow").text("states.working.shown")
        with self.active():
            self.finish()
            with self.page.tab(self.server.address + workflow_page.PAGE_PATH + "#code/normal/1", 1500):
                self.page.wait(f"The workflow page does not show {word}.", """
                    const state = document.querySelector('#lane .nm');
                    return !!state?.checkVisibility() && state.textContent.trim() === arguments[0];
                """, word)
                return self.page.script(WORKFLOW_PAGE)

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

    def open_controls(self, item: Item, action: Press) -> str:
        """Open the page that holds the control. Give the element that the selectors count from."""
        if not action.page:
            return self.open_item(item)
        self.finish()
        self.open_tab(action.page)
        return "html"

    def press_controls(self, selector: str, action: Press) -> None:
        for step in action.before:
            if isinstance(step, Click):
                self.page.press(f"{selector} {step.selector}")
            else:
                self.page.wait(f"The item has no field: {step.selector}", TYPE, f"{selector} {step.selector}", step.words)
        self.page.press(f"{selector} {action.selector}")

    def press(self, item: Item, action: Press) -> dict[str, object]:
        with self.active():
            action, revision = with_revision(item, action)
            selector = self.open_controls(item, action)
            before = item.record
            self.press_controls(selector, action)
            result = self.action_result(ACTION_RESULT, selector)
            if result["later"] == "applied":
                try:
                    wait_for("The page did not save the action.", lambda: item.record != before)
                    await_approval(item, revision)
                except Failed as error:
                    result["failure"] = str(error)
            self.finish()
            return result

    def press_in_fault(self, item: Item, action: Press, fault: AbstractContextManager[None],
                       reached: Callable[[str], bool]) -> dict[str, object]:
        """Press while the fault holds. Remove the fault after it had its effect, and read the last page result."""
        with self.active():
            action, revision = with_revision(item, action)
            selector = self.open_controls(item, action)
            failures: list[str] = []
            with fault:
                self.press_controls(selector, action)
                try:
                    wait_for(NO_EFFECT, lambda: reached(selector))
                except Failed as error:
                    failures.append(str(error))
            outcome = self.action_result(ACTION_RESULT, selector)
            if "failure" in outcome:
                failures.append(str(outcome["failure"]))
            try:
                await_approval(item, revision)
            except Failed as error:
                failures.append(str(error))
            self.finish()
            result = {"later": outcome["later"]}
            return {**result, "failure": " ".join(failures)} if failures else result

    def fault_shown(self, selector: str, log_start: int) -> bool:
        """Find the effect of a fault on the page, or in the lines of the server log after this position."""
        return (self.page.script(FAULT_SHOWN, selector) is True
                or PLAN_FAULT in self.server.log.read_bytes()[log_start:])


def last_shown_entry(keeper: staff.StaffId, item: list_records.ListItem) -> int:
    """Give the last log entry that has a row on the page. A question card shows a returned answer in place of a row."""
    question = the_list.question_item(item) is not list_records.NoQuestionItem.ORDINARY
    cards = {entry.what.identity for entry in item.log if question and isinstance(entry.what, list_records.ReturnedAnswer)}
    log = list_page.item_log(list_page.ListRecord(keeper, item), the_list.now().astimezone(user_zone()),
                             staff_names.read(), frozenset(), shown_filed_answers=cards)
    return max(int(index) for index in cast(list[str], re.findall(r'data-log-index="(\d+)"', log.markup)))


def with_revision(item: Item, action: Press) -> tuple[Press, str]:
    """Let an approval press only the button of the present Plan document. Give its revision, or an empty text.

    A new document does not change the item record, so the open page can still show the button of the old document.
    """
    if '[value="approve-plan"]' not in action.selector:
        return action, ""
    path = plan_document.document(item.record)
    if not isinstance(path, Path):
        raise Failed("The Plan has no document to approve.")
    revision = plan_sequence.read(path.read_bytes().decode()).revision
    return replace(action, selector=f'{action.selector}[data-revision="{revision}"]'), revision


def await_approval(item: Item, revision: str) -> None:
    """Wait for the end of the Plan press. After an approval, it must have the revision of the document.

    The page ends the press before it saves the corrections for the producer, so wait for that message too.
    """
    wait_for("The plan approval did not end.",
             lambda: not isinstance(plan_press.read(item.keeper, item.identity), plan_press.OpenPress))
    if revision:
        press = plan_press.read(item.keeper, item.identity)
        saved = press.value if isinstance(press, plan_press.NoPress) else press.revision
        if saved != revision:
            raise Failed(f"The page approved the wrong Plan document: {saved}. Expected {revision}.")
        if isinstance(press, plan_press.CompletePress) and press.for_producer:
            wait_for("The page did not save its message to the producer.",
                     lambda: not isinstance(the_list.action_words_notice(item.record, press.request), the_list.NoPageRequest))


def notice_waits(item: Item) -> bool:
    """Find a notice that the page server sends again on its timer. It repeats an assignment only at its start."""
    return any(not notice.assignment_notice and list_page.feedback_waits(notice)
               for notice in the_list.feedback_requests(item.record).values())


@contextmanager
def collect(part: str, failures: list[str]) -> Generator[None]:
    """Keep a failure in its operation. The other parts can still give results."""
    try:
        yield
    except Exception as error:
        failures.append(f"{part}: {error}")


def unsent_answers() -> set[tuple[str, str]]:
    """Name each picture answer that the page server did not send yet to all its recipients."""
    directory = image_store.images_root(review_link.review_root())
    return {(identity, key) for identity in image_store.saved_answer_ids(directory)
            for key, attempt in image_store.read_answers(directory, identity)["attempts"].items()
            if image_store.answer_needs_delivery(attempt)}


def question_reply(lines: list[OutboxLine]) -> tuple[str, ...]:
    """Read the program and its arguments from the reply command of a Studio message. Without the command, give no words."""
    for line in lines:
        if line["program"] != "send":
            continue
        for word in (*line["arguments"], line["text"]):
            if command := REPLY_COMMAND.search(word):
                return tuple(shlex.split(command["words"]))
    return ()


def wait_for_question_delivery(item: Item, request: str) -> None:
    """Check the delivery that Studio saves after the reply command reaches the outbox."""
    page = change_page.ReviewPage(item.path, item.path.parent, (request,), "")
    status = change_page.DeliveryStatus(review_link.review_root())

    def delivered() -> bool:
        saved = status.metadata_page(page)
        return isinstance(saved, change_page.ReviewMessagePage) and saved.delivery_confirmed()

    wait_for("Studio did not save the Question delivery.", delivered)


def failed_send(line: OutboxLine) -> bool:
    return line["program"] == "send" and line["answer"].startswith("FAILED")


def one_failure_each(lines: Sequence[OutboxLine]) -> list[OutboxLine]:
    """Keep one line for the repeated failures of one message. The number of attempts depends on the time."""
    kept: list[OutboxLine] = []
    failed: list[tuple[list[str], str]] = []
    for line in lines:
        if failed_send(line):
            message = (line["arguments"], line["text"])
            if message in failed:
                continue
            failed.append(message)
        kept.append(line)
    return kept


def did_nothing(output: str) -> bool:
    """These tools succeed and tell in the first words that they changed nothing."""
    return output.startswith(("not taken", "unchanged"))


def with_sends(outcome: dict[str, object], reason: str, sent: Callable[[], bool]) -> dict[str, object]:
    """Wait until the messages of a page action are in the outbox. A time-out is a failure of the action."""
    if "failure" not in outcome:
        try:
            wait_for(reason, sent)
        except Failed as error:
            return {**outcome, "failure": str(error)}
    return outcome


@contextmanager
def broken_write(path: Path) -> Generator[None]:
    """Make each write of the file fail. A file that exists stays readable, because only its folder refuses a write."""
    if path.exists():
        folder = path.parent
        mode = stat.S_IMODE(folder.stat().st_mode)
        folder.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        try:
            yield
        finally:
            folder.chmod(mode)
    else:
        path.mkdir(parents=True)
        try:
            yield
        finally:
            shutil.rmtree(path)


def next_number(root: Path) -> int:
    """Read the next item number from this state folder. Give 0 when no item reserved a number."""
    path = root / staff.list_keeper_id() / "list/.next-number"
    return int(path.read_bytes()) if path.is_file() else 0


def outbox_path() -> Path:
    return REPORT.parent / OUTBOX.name


def outbox_end() -> int:
    return outbox_path().stat().st_size


def read_outbox(start: int, end: int) -> list[OutboxLine]:
    """Read the lines between these positions."""
    with outbox_path().open("rb") as stream:
        _ = stream.seek(start)
        return [cast(OutboxLine, json.loads(line)) for line in stream.read(end - start).splitlines()]


class Original(Enum):
    ABSENT = "The file did not exist."


class Validation:
    def __init__(self, roles: dict[str, ScriptedRole], pages: Pages) -> None:
        self.roles: dict[str, ScriptedRole] = roles
        self.pages: Pages = pages
        self.items: dict[str, Item] = {}
        # The work result records these owners.
        self.owners: tuple[str, ...] = tuple(name for name in roles if name != KEEPER)
        self.names: Names = Names({}, {role.row.id: name for name, role in roles.items()}, START)
        self.names.roles[staff.list_keeper_id()] = KEEPER
        self.runs: dict[str, str] = {}
        self.originals: dict[Path, bytes | Original] = {}
        # The files that the current operation wrote or put back.
        self.written: set[Path] = set()
        self.reply_command: tuple[str, ...] = ()
        # The store and the outbox position that the last operation read.
        self.baseline: StoreSnapshot = StoreSnapshot(SEALED / "work/before", {})
        self.outbox_read: int = 0
        self.late_day: str = ""
        self.open_lines: set[tuple[str, str]] = set()
        self.accepted: set[str] = set()

    def placeholders(self, operation: Operation, at: datetime) -> Placeholders:
        return Placeholders(self.items, self.roles, at, f"run-{operation.name}", self.runs)

    def start(self, action: Tool, values: Placeholders) -> ToolStart:
        arguments = values.arguments(action)
        program = INSTALLED / action.program
        if isinstance(action, AnswerQuestion):
            if not self.reply_command:
                raise Failed("The producer received no Question reply command.")
            program = INSTALLED / self.reply_command[0]
            arguments = (*self.reply_command[1:], *arguments)
        return start_tool(self.roles[action.role], arguments, program=program)

    def tool(self, action: Tool, values: Placeholders) -> None:
        """Run the tool. It must do its work."""
        start = self.start(action, values)
        if start.refusal or did_nothing(start.output):
            raise Failed(start.refusal or start.output)
        _ = self.error_words(start)

    def error_words(self, start: ToolStart, expected: str = "") -> str:
        """Give the error lines about the items of the run from a start that ended with 0. They must be the expected words.

        Leave out the other lines, because an item of the copied List can have an old fault.
        """
        numbers = self.names.items.keys() | set(self.reserved_numbers(record_store.state_root()))
        words = "\n".join(line for line in start.errors.splitlines()
                          if numbers & item_numbers(line) or any(re.search(rf"\b{re.escape(question)}\b", line) for question in self.names.questions))
        if words != expected:
            raise Failed(f"The tool gave the errors {words!r}. Expected {expected!r}.")
        return words

    def refusal_words(self, action: Refusal, start: ToolStart, values: Placeholders) -> str:
        """Give the words of a start that did not do the work. They must be the expected words."""
        reason = values.text(action.reason)
        command = f"{Path(action.program).name} {action.arguments[0]}"
        words, expected = ((start.refusal, f"{command} ended with 1: stderr: {reason}") if start.refusal
                           else (start.output, reason))
        if self.names.normalize(words) != self.names.normalize(expected):
            raise Failed(f"The tool gave {words!r}. Expected refusal {reason!r}.")
        _ = self.error_words(start)
        return words

    def together(self, action: Together, operation: Operation, at: datetime) -> str:
        """Start the tool two times. Name the runs by their result, because either start can win."""
        values = self.placeholders(operation, at)
        runs = (f"{values.run}-first", f"{values.run}-second")
        commands = [replace(values, run=run).arguments(action.tool) for run in runs]
        starts = start_together(self.roles[action.tool.role], commands, program=INSTALLED / action.tool.program)
        lost = {run: start for run, start in zip(runs, starts, strict=True) if start.refusal or did_nothing(start.output)}
        winners = [run for run in runs if run not in lost]
        if len(winners) != 1:
            raise Failed(f"{len(winners)} starts did the work. Expected 1. "
                         + " ".join(start.refusal or start.output for start in lost.values()))
        winner, = winners
        _ = self.error_words(starts[runs.index(winner)])
        (loser, start), = lost.items()
        self.runs[operation.name] = winner
        self.names.runs.update({winner: values.run, loser: f"{values.run}-lost"})
        return self.refusal_words(action.tool, start, replace(values, run=winner))

    def unsent_tool(self, action: FailedSend, values: Placeholders, cursor: int) -> str:
        """Run the tool while each send fails. It can stop, or save its work and end with 0. The error words are the result."""
        with sends_with("failed 3"):
            start = self.start(action.action, values)
        if not any(map(failed_send, read_outbox(cursor, outbox_end()))):
            raise Failed(f"{NO_EFFECT} {start.refusal}".rstrip())
        errors = self.error_words(start, values.text(action.error))
        self.wait_for_notices()
        return start.refusal or errors

    def unsaved_tool(self, action: Tool, values: Placeholders, fault: AbstractContextManager[None]) -> str:
        """Run the tool while its write fails. The error words are the result."""
        with fault:
            start = self.start(action, values)
        if not start.refusal:
            raise Failed(NO_EFFECT)
        return start.refusal

    def write_file(self, file: WriteFile, values: Placeholders) -> None:
        path = values.path(file.path)
        content = file.content if isinstance(file.content, bytes) else values.text(file.content).encode()
        if path not in self.originals:
            self.originals[path] = path.read_bytes() if path.exists() else Original.ABSENT
        path.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(path, content)
        self.written.add(path)

    def restore_file(self, path: Path) -> None:
        if path not in self.originals:
            raise Failed(f"No operation replaced {path}.")
        original = self.originals.pop(path)
        if isinstance(original, Original):
            path.unlink()
        else:
            write_bytes_atomic(path, original)
        self.written.add(path)

    def wait_for_notices(self) -> None:
        """Wait until the page server sent each saved notice again, so no later operation gets the message."""
        wait_for("The page server did not send the saved notice again.",
                 lambda: not any(notice_waits(item) for item in self.items.values() if item.path.exists()))

    def reserved_numbers(self, root: Path) -> range:
        """Give the item numbers that this state folder reserved after the last operation."""
        first = next_number(self.baseline.root)
        return range(first, next_number(root)) if first else range(0)

    def unsent_notices(self) -> set[tuple[str, str]]:
        """Name each saved notice that the page server did not send yet. A press can also make an item with a notice."""
        keeper = staff.list_keeper_id()
        items = {*self.items.values(), *(Item(keeper, f"L{number}")
                                         for number in self.reserved_numbers(record_store.state_root()))}
        return {(item.identity, request) for item in items if item.path.exists()
                for request, notice in the_list.feedback_requests(item.record).items()
                if notice.state == "pending" and notice.can_deliver()}

    def sent_after(self, action: Press | MoveUp, cursor: int,
                   work: Callable[[], dict[str, object]]) -> dict[str, object]:
        """Do the page action. The page server replies first and sends its messages later, so wait for them."""
        notices = self.unsent_notices()
        if isinstance(action, MoveUp) or not action.sends:
            return with_sends(work(), "The page server did not send its message.",
                              lambda: self.unsent_notices() <= notices)
        answers = unsent_answers()
        return with_sends(work(), "The page server did not send its message.",
                          lambda: (any(line["program"] == "send" and not self.names.copied_fault(line)
                                       for line in read_outbox(cursor, outbox_end()))
                                   and unsent_answers() <= answers and self.unsent_notices() <= notices))

    def act(self, operation: Operation, at: datetime, cursor: int) -> tuple[str, dict[str, object]]:
        """Do the action. Give the words of a tool that refused it, and the page result."""
        values = self.placeholders(operation, at)
        for file in operation.files:
            self.write_file(file, values)
        match operation.action:
            case Refusal() as action:
                return self.refusal_words(action, self.start(action, values), values), {}
            case Tool() as action:
                self.runs[operation.name] = values.run
                self.tool(action, values)
            case Together() as action:
                return self.together(action, operation, at), {}
            case FileQuestion() as action:
                filed = self.pages.file_question(self.roles[action.recipient].row.id, values.text(action.words))
                return "", with_sends(filed, "Studio sent no reply command for the Question.",
                                      lambda: bool(question_reply(read_outbox(cursor, outbox_end()))))
            case MoveUp() as action:
                return "", self.sent_after(action, cursor, partial(
                    self.pages.move_up, self.items[operation.items[0]], self.roles[action.owner].row.id))
            case Press() as action:
                return "", self.sent_after(action, cursor, partial(
                    self.pages.press, self.items[operation.items[0]], values.press(action)))
            case FailedSend() as action:
                self.runs[operation.name] = values.run
                return self.unsent_tool(action, values, cursor), {}
            case BrokenWrite() as action:
                fault = broken_write(values.path(action.path))
                if isinstance(action.action, Press):
                    reached = partial(self.pages.fault_shown, log_start=self.pages.server.log.stat().st_size)
                    return "", self.sent_after(action.action, cursor, partial(
                        self.pages.press_in_fault, self.items[operation.items[0]], values.press(action.action),
                        fault, reached))
                self.runs[operation.name] = values.run
                return self.unsaved_tool(action.action, values, fault), {}
            case WriteFile() as action:
                self.write_file(action, values)
            case RestoreFile() as action:
                self.restore_file(values.path(action.path))
            case RestartPages():
                self.pages.restart()
            case OldStep() as action:
                item = self.items[action.item]
                event = list_records.StepStarted(values.run, action.working_count, "checkpoint", "director", action.step,
                                                 datetime.fromisoformat(values.text(action.started)))
                _ = the_list.record_step(item.keeper, item.identity, event, source="checkpoint")
            case NotBuilt():
                raise Failed("The action is not built.")
        return "", {}

    def new_numbers(self, after: StoreSnapshot) -> list[int]:
        """Give each number that the operation made or reserved. Leave out the items of the copied List."""
        folder = Path(staff.list_keeper_id()) / "list"
        files = {int(path.stem[1:]): path for path in after.stamps.keys() - self.baseline.stamps.keys()
                 if path.parent == folder and item_file(path)}
        numbers = files.keys() | set(self.reserved_numbers(after.root))
        members = {str(role.row.id) for name, role in self.roles.items() if name != KEEPER}

        def copied(number: int) -> bool:
            if number not in files:
                return False
            fields = record_fields(files[number], (after.root / files[number]).read_bytes())
            return not members.intersection((str(fields.get("owner")), str(fields.get("producer"))))

        return sorted(number for number in numbers if number not in self.names.items and not copied(number))

    def record_additions(self, operation: Operation, after: StoreSnapshot, pages: dict[str, object]) -> None:
        action = operation.action.action if isinstance(operation.action, (FailedSend, BrokenWrite)) else operation.action
        adds = isinstance(action, FileQuestion) or (
            isinstance(action, Tool) and not isinstance(action, Refusal) and action.arguments[0] == "add")
        expected = (*(operation.items[:1] if adds else ()), *operation.makes)
        numbers = self.new_numbers(after)
        keeper = staff.list_keeper_id()
        for name, number in zip(expected, numbers):
            item = Item(keeper, f"L{number}")
            self.items[name] = item
            self.names.items[number] = name
            if isinstance(action, FileQuestion):
                registration = cast(list[object], json.loads(str(
                    record_fields(item.path, item.path.read_bytes())["question_registration"])))
                details = cast(dict[str, object], registration[2])
                self.names.questions[str(details["review_id"])] = name
                if operation.name == "workflow.question":
                    submission = cast(dict[str, str], details["review_submission"])
                    wait_for_question_delivery(item, submission["request_id"])
                    pages["delivery"] = "delivered"
        if len(numbers) != len(expected):
            raise Failed(f"The operation made {len(numbers)} items. Its row names {len(expected)}.")

    def late_writes(self, now: StoreSnapshot, when: str) -> Generator[str]:
        """Name each write after the last operation."""
        for name, fields in without_projections(self.baseline.diff(now, self.names)).items():
            yield f"{when} this operation: {name} changed: {', '.join(fields)}."

    def finish_late_day(self, failures: list[str]) -> None:
        failures.extend(f"Missing late line for {producer}. {text}" for producer, text in sorted(self.open_lines))
        self.open_lines.clear()

    def check_late_notices(self, lines: Sequence[OutboxLine], at: datetime, before: StoreSnapshot, failures: list[str]) -> None:
        """Recheck each producer without an accepted notice at the time of this attempt."""
        notices = [(producer, line) for line in lines if (producer := late_recipient(line))]
        if not notices:
            return
        zone = user_zone()
        day = at.astimezone(zone).date().isoformat()
        if day != self.late_day:
            self.finish_late_day(failures)
            self.late_day = day
            self.accepted.clear()
        self.open_lines = {pair for pair in self.open_lines if pair[0] in self.accepted}
        optional_lines: set[tuple[str, str]] = set()
        members, end = staff.local_snapshot(), the_list.now()
        for row in the_list.display_list_records(include_closed=False):
            item = row.item
            if item.producer in self.accepted or item.number in self.names.items or members.by_id(item.producer) is None:
                continue
            # The workflow scan can add items after the job sends the notices.
            if Path(row.keeper, "list", f"{item.id}.md") not in before.stamps:
                continue
            model = list_settings.Model.OLD
            if item.question_kind is list_records.QuestionItemKind.TO_NATE and not the_list.has_open_followup(item):
                model = list_settings.read_model(list_records.folder(row.keeper))
            reason = the_list.late_reason(item, at, zone=zone, model=model)
            target = self.open_lines if reason else optional_lines
            if reason or (reason := the_list.late_reason(item, end, zone=zone, model=model)):
                target.add((item.producer, f"L{item.number} {item.title[:80]} — {reason}"))
        for producer, notice in notices:
            heading, *items = notice["text"].split("\n")
            arguments = notice["arguments"]
            if (producer in self.accepted or arguments[:2] != ["--to", producer] or f"list-late:{day}:{producer}" not in arguments
                    or heading != f"Late Working items for {day} ({len(items)})" or not items):
                failures.append(f"Wrong late notice for {producer} on {day}. {notice['text']}")
            matched: set[tuple[str, str]] = set()
            for index, text in enumerate(items):
                number = re.match(r"L(\d+) ", text)
                if number and int(number[1]) in self.names.items:
                    continue
                pair = producer, text
                if pair in matched or pair not in self.open_lines and pair not in optional_lines:
                    failures.append(f"Unexpected late line for {producer}. {text}")
                else:
                    matched.add(pair)
                    items[index] = f"Copied {text}"
            if not failed_send(notice):
                self.accepted.add(producer)
                self.open_lines.difference_update(matched)
            notice["text"] = "\n".join((heading, *items))
        if self.open_lines:
            complete = list_records.folder(staff.list_keeper_id()) / ".late-working/complete"
            if complete.is_file() and complete.read_text().strip() == day:
                self.finish_late_day(failures)

    def late_sends(self, end: int, when: str) -> Generator[str]:
        """Name each message after the last operation. Leave out the fault messages of the copied List."""
        for line in read_outbox(self.outbox_read, end):
            if not self.names.copied_fault(line):
                yield f"{when} this operation: {line['program']} {' '.join((*line['arguments'], line['text']))}".rstrip()

    def run(self, operation: Operation, at: datetime) -> OperationResult:
        action = operation.action
        if isinstance(action, NotBuilt):
            return OperationResult(operation.name, action, [], {}, {})
        refusal = ""
        failures: list[str] = []
        self.names.operation(operation.name, at)
        self.written.clear()
        pages: dict[str, object] = {}
        changed: Records = {}
        records: object = {}
        sent: object = []
        work: object = {}
        ready = False
        cursor = -1
        if not isinstance(action, Press):
            with collect("pages", failures):
                self.pages.finish()
        begun = self.baseline.root.exists()
        with collect("records", failures):
            before = StoreSnapshot.capture(record_store.state_root())
            if begun:
                failures.extend(self.late_writes(before, "Before"))
            self.baseline.preserve(before)
            ready = True
        with collect("outbox", failures):
            cursor = outbox_end()
            if begun:
                failures.extend(self.late_sends(cursor, "Before"))
            self.outbox_read = cursor
        with collect("action", failures):
            set_clock(CLOCK_OFFSET, at)
            refusal, outcome = self.act(operation, at, cursor)
            if "failure" in outcome:
                failures.append(f"action: {outcome.pop('failure')}")
            if outcome:
                pages["action"] = outcome
        if ready:
            with collect("records", failures):
                after = StoreSnapshot.capture(record_store.state_root())
                with collect("items", failures):
                    self.record_additions(operation, after, pages)
                changed = self.baseline.diff(after, self.names)
                if isinstance(action, Refusal) and refusal and without_projections(changed):
                    failures.append("The refused action changed a record.")
                if isinstance(action, Tool) and action.arguments[0] == "set-hold":
                    role = action.arguments[1]
                    row = staff.local_snapshot().rows_by_id[self.roles[role].row.id]
                    changed["staff"] = {role: "paused" if isinstance(row.paused, staff.Paused) else "active"}
                records = self.names.normalize(changed)
                self.baseline.preserve(after)
        # The operation can name its new items now.
        refusal = str(self.names.normalize(refusal))
        if "action" in pages:
            pages["action"] = self.names.normalize(pages["action"])
        if cursor >= 0:
            with collect("outbox", failures):
                end = outbox_end()
                lines = read_outbox(cursor, end)
                self.outbox_read = end
                if isinstance(action, FileQuestion):
                    self.reply_command = question_reply(lines)
                if ready:
                    self.check_late_notices(lines, at, before, failures)
                sent = self.names.normalize(one_failure_each(lines) if isinstance(action, FailedSend) else lines)
        with collect("work", failures):
            work = self.names.normalize(work_read(self.items, self.roles, self.owners))
        renamed = conf.path("workflow") in self.written
        if renamed:
            with collect("words", failures):
                self.pages.read_words()
        for name, item in self.items.items():
            # A plan save can reserve the number before the item has a file.
            if (name in operation.items or name in changed) and item.path.exists():
                with collect(f"pages.{name}", failures):
                    pages[name] = self.names.normalize(self.pages.read(item, operation=operation.name))
        if renamed:
            with collect("pages.workflow", failures):
                pages["workflow"] = self.names.normalize(self.pages.workflow())
        return OperationResult(operation.name, records, sent, work, pages,
                               tuple(str(self.names.normalize(error)) for error in failures), refusal)

    def run_last(self, operation: Operation, at: datetime) -> OperationResult:
        """Do the last operation of the part. No later operation can find its late changes, so look for them now."""
        return self.with_late_changes(self.run(operation, at))

    def runs_of(self, operations: Sequence[Operation]) -> list[Callable[[Operation, datetime], OperationResult]]:
        """Give the method that does each operation of the part."""
        return [self.run_last if operation is operations[-1] else self.run for operation in operations]

    def with_late_changes(self, result: OperationResult) -> OperationResult:
        """Add each write and message after the last operation to its failures."""
        if not self.baseline.root.exists():
            return result
        failures: list[str] = []
        self.finish_late_day(failures)
        with collect("pages", failures):
            self.pages.finish()
        with collect("records", failures):
            failures.extend(self.late_writes(StoreSnapshot.capture(record_store.state_root()), "After"))
        with collect("outbox", failures):
            failures.extend(self.late_sends(outbox_end(), "After"))
        return replace(result, failures=(*result.failures, *(str(self.names.normalize(error)) for error in failures)))


class OperationTimeout(BaseException):
    """Stop the operation even inside a result collector."""


def operation_timeout(number: int, frame: FrameType | None) -> None:
    del number, frame
    cancellation.stop(OperationTimeout())


def selected_parts(name: str) -> tuple[Part, ...]:
    return PARTS if name == ALL_PARTS else tuple(part for part in PARTS if part.name == name)


def first_operations(part: Part, first: int) -> tuple[Operation, ...]:
    return part.operations if first == ALL_OPERATIONS else part.operations[:first]


def close_copied_scan(keeper: staff.StaffId) -> None:
    # The validation clock makes the daily scan due. Its results depend on the items in the copy.
    store = list_records.item_store(keeper)
    state = workflow_scan_job.read_state(store.folder())
    # The scan saves its number before its item, and its end before the close. The copy can hold either half.
    if isinstance(state, workflow_scan_job.NoScan) or not store.path(f"L{state.scheduled}").is_file():
        return
    scan = list_records.load(keeper, f"L{state.scheduled}")
    if scan.state is not list_records.ItemState.CLOSED:
        repeated = isinstance(scan.schedule, list_records.ScheduledSeries)
        _ = the_list.close(keeper, scan.id, "Skip the daily scan during validation.", source="List validation",
                           schedule_scope=the_list.ScheduleScope.ALL if repeated else the_list.ScheduleScope.UNSPECIFIED)


def settle_copied_notices() -> None:
    """Keep server recovery of copied notices out of the first operation."""
    def sent(item: list_records.ListItem, notice: list_records.PageFeedback) -> list_records.PageFeedback:
        del item
        return replace(notice, state="sent", alerted_to="", failed_recipients=(), action_words_unconfirmed=False)

    for pending in review_submissions.pending_initial_deliveries(
            review_link.review_root(), failed=lambda path, error: path.unlink(missing_ok=True)):
        review_submissions.initial_marker(pending.address).unlink(missing_ok=True)

    for row in the_list.display_list_records(include_closed=True):
        for notice in the_list.feedback_requests(row.item).values():
            priority = notice.priority
            if isinstance(priority, list_records.PriorityWordsRequest) and priority.save is list_records.PriorityWordsSave.PREPARED:
                request = notice.request.removesuffix("-words")
                recovered = the_list.recover_priority_words(row.keeper, row.item.id, request, wait=True)
                if not isinstance(recovered, list_records.PageFeedback):
                    continue
                notice = recovered
            if list_page.feedback_waits(notice):
                the_list.deliver_feedback(row.keeper, row.item.id, notice.request, sent,
                                          retry_words=notice.action_words_unconfirmed)


def main(revision: str, part: Part, first: int) -> int:
    """Run the first operations of one part in the box."""
    operations = first_operations(part, first)
    results: list[OperationResult] = []
    set_clock(CLOCK_OFFSET, START)
    roles = make_roles(part.roles)
    # Only the copy uses the new model. The setting of the real List does not change.
    keeper = staff.list_keeper_id()
    list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
    close_copied_scan(keeper)
    settle_copied_notices()
    _ = the_list.refresh_list_projections()
    with PageServer() as server, ExitStack() as resources:
        pages = Pages(server)
        _ = resources.callback(pages.close)
        validation = Validation(roles, pages)
        faults = record_store.state_root() / ".review-save-faults/state.json"
        if faults.is_file():
            state = cast(dict[str, dict[str, dict[str, str]]], json.loads(faults.read_text(encoding="utf-8")))
            validation.names.copied_faults.update(fault["generation"] for fault in state["faults"].values())
        with cancellation.deferred_stops():
            for row in staff.local_snapshot().rows:
                cancellation.check()
                if row.id == keeper:
                    validation.names.roles[row.current_session] = KEEPER
            limit = conf.read(manifest.CONFIG).whole("validation.operation_seconds")
            _ = signal.signal(signal.SIGALRM, operation_timeout)
            expected = len(operations)
            at = START - timedelta(hours=1)
            for operation, run in zip(operations, validation.runs_of(operations), strict=True):
                cancellation.check()
                at += timedelta(hours=1) + operation.later
                start = time.monotonic()
                _ = signal.alarm(limit)
                try:
                    try:
                        result = cancellation.interruptible(partial(run, operation, at))
                    finally:
                        _ = signal.alarm(0)
                    cancellation.check()
                except OperationTimeout:
                    pages.close()
                    result = OperationResult(operation.name, {}, [], {}, {}, (f"Operation exceeded {limit} seconds.",))
                results.append(result)
                for failure in result.failures:
                    print(f"{part.name}: {operation.name}: {failure}", file=sys.stderr)
                if not isinstance(operation.action, NotBuilt):
                    write_report(REPORT, revision, results, expected=expected)
                    print(f"{part.name}: {operation.name} {time.monotonic() - start:.1f}s", flush=True)
        write_report(REPORT, revision, results, expected=expected)
    return int(any(result.failures for result in results))


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("revision")
    _ = parser.add_argument("--part", choices=tuple(part.name for part in PARTS), required=True, help="The part to run.")
    _ = parser.add_argument("--first", type=int, default=ALL_OPERATIONS,
                            help="Run only this number of operations from the start of the part. 0 runs all of them.")
    return parser.parse_args()


if __name__ == "__main__":
    options = arguments()
    chosen, = selected_parts(cast(str, options.part))
    raise SystemExit(main(cast(str, options.revision), chosen, cast(int, options.first)))
