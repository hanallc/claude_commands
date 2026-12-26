"""Run the full test of the List cutover on two equal sealed copies and collect its report.

`list_copy.py full` runs the List operations in the second copy. It then starts this file in the box of the first copy.
The program in the box does the recovery rehearsal, the cutover, the owner moves, one item and the daily follow-up.
It saves full.json after each part, so a run that ends early keeps the finished parts.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, redirect_stdout
from copy import deepcopy
from datetime import date, datetime
from os.path import commonprefix
from pathlib import Path
from typing import TypedDict, cast
from unittest.mock import patch

from scripts.direct import plan_history
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import shown_time
from scripts.list_copy import box, manifest, validation, validation_result
from scripts.list_copy.box import CLOCK_OFFSET, HOME, INSTALLED, OUTBOX, REAL_CODE, REPORT, SEALED, SealedCopy, copy_store
from scripts.list_copy.inside import ScriptedRole, box_browser, outbox, proof_roles
from scripts.list_copy.proof import Item, Page, need
from scripts.list_copy.validation_actions import PRODUCER
from scripts.list_copy.validation_list import FIRST, SECOND
from scripts.list_copy.validation_report import (
    EMPTY_FULL_RUN, EMPTY_LIST_REPORT, FullRun, ListReport, LostBlocked, OwnerMove, StayingFault, StopStep, WatchedItem,
    write_page,
)
from scripts.list_copy.wait import Failed, wait_for
from scripts.list_stop import admission, backup, list_stop
from scripts.message import session_send
from scripts.production import (
    cutover, followers, list_records, list_settings, owner_mapping, owner_transfer, staff, the_list, unit_queue,
    unit_queue_map, workflow_scan_job,
)
from scripts.production.cutover_plan import ChangeReason
from scripts.production.cutover_proof import BoxPrograms, IndependentServer, checkout_revision, records
from scripts.production.followers import FOLLOW_SOURCE
from scripts.production.list_records import (
    Eta, EtaDescription, EtaRange, FieldChange, ItemState, ListItem, NoStep, StepStarted, WorkStep, shown_step,
)
from scripts.review_links import page_frame

type View = Callable[[Page], AbstractContextManager[str]]

PROGRAM = "scripts/list_copy/full_run.py"
MAPPING = INSTALLED / "scripts/production/owner_mapping.py"
TRANSFER = INSTALLED / "scripts/production/owner_transfer.py"
SCAN = INSTALLED / "scripts/production/workflow_scan_job.py"
OWNER_ITEM = 1103
WATCHED = (2592,)
ITEM_TITLE = "Check the full run of the move to the new work queue"
RECORDING = "recording.mp4"
PICTURES = ("full-studio", "full-item", "full-queue", "full-working", "full-delivered", "full-follow-up")
FILES = ("report.json", "full.json", "changes.json", "report.html", "report.md", "plan.json", OUTBOX.name, "server.log",
         "failure.png", RECORDING, "recovery/report.md", "recovery/plan.json", *(f"{name}.png" for name in PICTURES))
# Each row gives a cutover step, its name and the parts of the cutover report that measure it.
STOP_STEPS = (
    (2, "End the actions that run now", ("Drain",)),
    (3, "Save a backup", ("Backup",)),
    (4, "Change the items", ("Change",)),
    (5, "Check the items", ("Check",)),
    (6, "Start the new List and check the pages", ("Switch and restart", "Read checks")),
    (7, "Start the List again", ("Release command",)),
)
RESULTS = {
    ChangeReason.FIRST_STEP.name: "The List shows its first work step.",
    ChangeReason.AFTER_RUN.name: "It goes to Queued. Its start time becomes the time that it waits for.",
    ChangeReason.LINK_MARK.name: "It loses the Blocked mark.",
    ChangeReason.QUESTION_WORKING.name: "It goes to Working.",
}
CODE_STEPS = (WorkStep.REVIEWING, WorkStep.TESTING, WorkStep.MERGING, WorkStep.PROVING)


class PlanEntry(TypedDict):
    """The keys of one change in plan.json that the report uses."""
    number: int
    title: str
    reasons: list[str]


class SourceEntry(TypedDict):
    key: str


class MovedEntry(TypedDict):
    """The keys of one entry in the report of an owner move that the report uses."""
    entry: SourceEntry
    items: list[int]
    made: bool


class MoveData(TypedDict):
    entries: list[MovedEntry]


class NotRun(Exception):
    """A part cannot run. The message gives the reason."""


def clear_report(folder: Path) -> None:
    for name in FILES:
        (folder / name).unlink(missing_ok=True)


@contextmanager
def continue_after(subject: str, failures: list[str] | None = None) -> Generator[None]:
    """Print an error, add it to the failures and continue. A stop signal still ends the run."""
    try:
        yield
    except Exception as error:
        words = f"{subject}: {error or type(error).__name__}"
        print(words, file=sys.stderr, flush=True)
        if failures is not None:
            failures.append(words)


def copy_documents(copy: SealedCopy, paths: Iterable[Path]) -> None:
    """Copy each file that the copy does not hold. The box binds a file outside the home at its real path."""
    places = copy.folder / "outside-home"
    for path in paths:
        stored = any(path.is_relative_to(store.path) for store in copy.stores)
        if stored or not path.is_file() or copy.path(path).exists():
            continue
        copy_store(manifest.Store("owner_document", path), copy.path(path))
        if not path.is_relative_to(HOME):
            listed = places.read_text(encoding="utf-8").splitlines()
            _ = places.write_text("\n".join([*listed, str(path)]), encoding="utf-8")


def copy_owner_reviews(copy: SealedCopy) -> list[str]:
    """Copy the marks of the owners, the files that they name and the add-on files of the open runs. Give the failures."""
    failures: list[str] = []
    with continue_after("The run did not copy all files of the owners", failures):
        folder = owner_mapping.mapping_path(staff.StaffId("owner")).parent
        if folder.is_dir():
            copy_store(manifest.Store("owner_reviews", folder, ("*.lock",)), copy.path(folder))
        for path in folder.glob("*.json"):
            if path.stem.endswith(("-report", "-answers")):
                continue
            with continue_after(f"The run did not copy all files that {path} names", failures):
                mapping = owner_mapping.load(staff.StaffId(path.stem))
                copy_documents(copy, {*mapping.plans, *mapping.add_ons, *(row.entry.path for row in mapping.reviewed)})
        copy_documents(copy, [(row.run.path / "next_items_pending.md").resolve() for row in staff.local_snapshot().rows
                              if isinstance(row.run, staff.OpenRun)])
    return failures


def read_list_report(path: Path) -> ListReport | None:
    """Read the report of part (a). A damaged report gives None."""
    try:
        saved = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except ValueError:
        return None
    if isinstance(saved, dict) and cast(dict[str, object], saved).keys() >= EMPTY_LIST_REPORT.keys():
        return cast(ListReport, cast(object, saved))
    return None


def add_list_failures(folder: Path, failures: Sequence[str]) -> bool:
    """Add the errors of part (a) itself to its report. An absent or damaged report is also an error.

    A new report expects no operations, so the page does not count the absent results as one more failure.
    Give True if there is no error.
    """
    path = folder / "report.json"
    errors = list(failures)
    report = read_list_report(path) if path.exists() else None
    if report is None:
        if path.exists():
            errors.append("The file report.json of the List operations is damaged.")
        elif not errors:
            errors.append("The List operations ended before the first result.")
        report = deepcopy(EMPTY_LIST_REPORT)
        report["expected_count"] = 0
    if errors:
        report["failures"].extend({"operation": "list_operations", "detail": words} for words in errors)
        write_text_atomic(path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    return not errors


def compare_operations(approved: str | None, folder: Path) -> bool:
    """Save the differences from the text of the approved report in report.json. Give True if the compare found none.

    Without a compare, report.json does not get the key. The page then shows a missing result.
    """
    path = folder / "report.json"
    report = read_list_report(path)
    if approved is None or report is None or not report["operations"]:
        return True
    with continue_after("The run did not compare the List operations with the approved report"):
        with tempfile.TemporaryDirectory() as name:
            _ = (Path(name) / "report.json").write_text(approved, encoding="utf-8")
            report["differences"], notes = validation_result.compare_reports(Path(name), folder)
        print(*notes, sep="\n")
        write_text_atomic(path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    return not report.get("differences")


def list_operations(copy: SealedCopy, folder: Path, approved: str | None) -> bool:
    """Run part (a) in its own copy with the validation clock. A failure does not stop the other parts."""
    code = 1
    failures: list[str] = []
    with continue_after("The List operations did not end correctly", failures), box.same_start(copy) as other:
        code = validation.validate(other, folder)
    passed = add_list_failures(folder, failures) and code == 0
    return compare_operations(approved, folder) and passed


def cutover_parts(copy: SealedCopy, folder: Path, revision: str, owner_failures: Sequence[str],
                  stays: Sequence[int]) -> bool:
    """Run parts (b) to (e) in the box. Export the files before the copy closes."""
    command = copy.command([str(REAL_CODE / "scripts/lib/py"), str(REAL_CODE / PROGRAM), f"--revision={revision}",
                            *(f"--owner-failure={words}" for words in owner_failures),
                            *(f"--stays={number}" for number in stays)])
    try:
        limit = conf.read(manifest.CONFIG).number("validation.limit_seconds")
        return subprocess.run(command, stdin=subprocess.DEVNULL, timeout=limit, check=False).returncode == 0
    except subprocess.TimeoutExpired as error:
        print(f"The cutover parts did not end: {error}", file=sys.stderr)
        return False
    finally:
        _ = shutil.copytree(copy.work / REPORT.name, folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns("frames"))
        _ = shutil.copy2(copy.work / OUTBOX.name, folder)


def add_end_failure(folder: Path) -> None:
    """Add a failure for a bad end of the box after all parts passed. The page already shows each other bad end."""
    path = folder / "full.json"
    with continue_after("The run did not add the bad end of the box to full.json"):
        data = cast(FullRun, json.loads(path.read_text(encoding="utf-8")))
        if data["ended"] and all(part["state"] == "passed" and not part["failures"] for part in data["parts"]):
            last = data["parts"][-1]
            last["state"] = "failed"
            last["failures"] = ["All parts passed, but the program that ran them did not end correctly."]
            write_text_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def full(copy: SealedCopy, folder: Path, *, approved: str | None, cutover_only: bool, stays: Sequence[int]) -> int:
    """Run all parts, or only parts (b) to (e). Write the page, also after a failure."""
    revision = subprocess.check_output(["git", "-C", str(copy.code), "rev-parse", "HEAD"], text=True).strip()
    folder.mkdir(parents=True, exist_ok=True)
    try:
        listed = cutover_only or list_operations(copy, folder, approved)
        # The second copy must not get these files. They are not part of the List operations.
        owner_failures = copy_owner_reviews(copy)
        moved = cutover_parts(copy, folder, revision, owner_failures, stays)
        if not moved:
            add_end_failure(folder)
        return 0 if listed and moved else 1
    finally:
        print(write_page(folder))


def times(text: str) -> dict[str, float]:
    """Read the measured parts of a cutover report."""
    return {match[1]: float(match[2]) for match in re.finditer(r"(?m)^- (.+?) \| ([\d.]+) s$", text)}


def stop_steps(text: str, drain_limit: float) -> list[StopStep]:
    """Give the configured limit for the drain. No other step has a fixed limit."""
    measured = times(text)
    steps: list[StopStep] = []
    for step, name, parts in STOP_STEPS:
        seconds = sum(measured[part] for part in parts) if measured.keys() >= set(parts) else None
        steps.append({"step": step, "name": name, "limit_seconds": drain_limit if step == 2 else None,
                      "measured_seconds": seconds})
    return steps


def cutover_faults(text: str) -> list[str]:
    section = text.partition("## Faults\n")[2].partition("\n## ")[0].strip()
    return section.removeprefix("- ").split("\n- ") if section and section != "None." else []


def lost_blocked(plan: Iterable[PlanEntry], before: Mapping[int, ListItem]) -> list[LostBlocked]:
    """Give the items that lose Blocked, with the items and the next step that they had before."""
    return [{"number": row["number"], "title": row["title"], "after": list(the_list.after_numbers(before[row["number"]])),
             "next_step": before[row["number"]].next_step}
            for row in plan if ChangeReason.LINK_MARK.name in row["reasons"]]


def shown_eta(eta: Eta) -> str:
    """Give the ETA in the zone of the user. Give an empty text if the item has no ETA."""
    if isinstance(eta, datetime):
        return shown_time(eta, labeled=True)
    if isinstance(eta, date):
        return eta.strftime("%b %d, %Y")
    if isinstance(eta, EtaRange):
        return f"{shown_time(eta.earliest, labeled=True)} to {shown_time(eta.latest, labeled=True)}"
    return eta.text if isinstance(eta, EtaDescription) else ""


def staying_faults(numbers: Iterable[int], items: Mapping[int, ListItem]) -> list[StayingFault]:
    """Give the known faults that the move does not repair. An empty text shows a missing result."""
    return [{"number": number, "title": item.title if item else "", "time": shown_eta(item.eta) if item else ""}
            for number in numbers for item in (items.get(number),)]


def producer_name(item: ListItem | None, members: staff.StaffSnapshot) -> str:
    """Give the name of the producer of an item. Give an empty text if the staff does not hold it."""
    row = members.by_id(item.producer) if item else None
    return row.name if row else ""


def state_cause(item: ListItem) -> str:
    """Read the last change of the state from the log."""
    for entry in reversed(item.log):
        event = entry.what
        moment = shown_time(entry.time, labeled=True)
        if isinstance(event, str) and event.startswith("Scheduled run due") and entry.source == FOLLOW_SOURCE:
            return f"The List started it at {moment}."
        if isinstance(event, FieldChange) and "state" in event.fields:
            state = event.fields["state"]
            if entry.source.startswith(FOLLOW_SOURCE):
                return f"The List changed it to {state} at {moment}."
            return f"It changed to {state} at {moment}."
    return "Its log does not show a change of its state."


def wait_cause(number: int, items: Mapping[int, ListItem]) -> str:
    """Tell if an item that another item waits for is done."""
    other = items.get(number)
    if other is None:
        return f"It waits for item {number}, which is not in the copy."
    if not followers.link_done(number, items):
        return f"It waits for item {number}, which is {other.state}."
    end = followers.done_since(other)
    moment = f" since {shown_time(end, labeled=True)}" if isinstance(end, datetime) else ""
    return f"It waited for item {number}, which is done{moment}."


def watched_item(number: int, plan: Iterable[PlanEntry], before: Mapping[int, ListItem],
                 after: Mapping[int, ListItem]) -> WatchedItem:
    """Tell what the cutover did with one item, and the cause from its record and its log."""
    item = before.get(number)
    if item is None:
        return {"number": number, "title": "", "result": "The copy does not hold this item.", "cause": ""}
    results = [RESULTS[reason] for row in plan if row["number"] == number for reason in row["reasons"]]
    current = after.get(number)
    now = f"It is {current.state} after it." if current else "It is not in the List after it."
    causes = [wait_cause(link.number, before) for link in item.blocked_by]
    if run := the_list.follow_scheduled(item):
        causes.append(f"The List planned its start for {shown_time(run.start, labeled=True)}.")
    causes.extend(dict.fromkeys(state_cause(record) for record in (item, current) if record))
    return {"number": number, "title": item.title, "cause": " ".join(causes),
            "result": " ".join([*(results or ["The move to the new work queue does not change it."]),
                                f"It was {item.state} before the move to the new work queue.", now])}


def find_test_records(items: Iterable[ListItem], names: Iterable[str], clock: Path) -> list[str]:
    """Name each test role, test item and validation clock that is in the copy before the cutover."""
    found = [f"The copy holds the test role {name}." for name in names if name in (PRODUCER, FIRST, SECOND)]
    found.extend(f"The copy holds the test item {item.number}." for item in items
                 if item.title == ITEM_TITLE or any(change.source in (PRODUCER, FIRST, SECOND) for change in item.log))
    if clock.exists():
        found.append("The copy has a validation clock.")
    return found


def content() -> dict[str, backup.Entries]:
    """Read the entries of each store that the cutover saves."""
    return {store.name: backup.scan(store) for store in list_stop.read_settings().stores}


def captured(action: Callable[[], int]) -> tuple[int, str]:
    """Run one cutover command. Give its status and its text."""
    output = io.StringIO()
    try:
        with redirect_stdout(output):
            status = action()
    finally:
        print(output.getvalue(), end="", flush=True)
    return status, output.getvalue()


@contextmanager
def studio_view(page: Page) -> Generator[str]:
    with page.open(""):
        page.wait("Studio does not show.", "return !document.querySelector('[data-studio-old]')"
                  + " && !!document.querySelector('[data-studio-view-button]');")
        yield "body"


def item_view(item: Item) -> View:
    @contextmanager
    def view(page: Page) -> Generator[str]:
        record = item.record
        index = validation.last_shown_entry(item.keeper, record)
        selector = f'[data-list-item][data-key="{item.key}"]'
        with page.open(page_frame.list_item_fragment(item.keeper, record.number)):
            page.wait(f"The page does not show the saved {item.identity}.", validation.CURRENT_ITEM,
                      selector, index, record.log[index].time.isoformat(), "")
            yield selector
    return view


def queue_view(owner: staff.StaffId) -> View:
    @contextmanager
    def view(page: Page) -> Generator[str]:
        with page.open(""):
            page.press('[data-studio-view-button="org-chart"]')
            page.press(f'[data-org-person="{owner}"]')
            selector = f'[data-org-owner="{owner}"]'
            page.wait("The queue does not show.", "return !!document.querySelector(arguments[0]);", selector)
            yield selector
    return view


class Camera:
    """Take pictures with one browser. A failed picture stops no part, and the next one gets a new browser."""

    def __init__(self, server: IndependentServer, data: FullRun) -> None:
        self.server: IndependentServer = server
        self.data: FullRun = data
        self.session: ExitStack = ExitStack()
        self.page: Page | None = None
        self.frames: int = 0

    def close(self) -> None:
        self.page = None
        self.session.close()

    def shoot(self, name: str, view: View) -> None:
        try:
            if self.page is None:
                browser = self.session.enter_context(box_browser(Path(tempfile.mkdtemp()) / "browser"))
                self.page = Page(browser, self.server)
            # Studio serves a kept render to a navigation. This request makes a current one. It can be slow on a busy machine.
            _ = self.server.page("/console/studio.html", manifest.wait_seconds())
            with view(self.page) as selector:
                self.page.picture_of(name, selector)
        except Exception:
            self.close()
            raise

    def take(self, name: str, caption: str, view: View) -> None:
        try:
            self.shoot(name, view)
        except Exception as error:
            caption = f"{caption} The picture failed: {error}"
        self.data["pictures"].append({"file": f"{name}.png", "caption": caption})

    def frame(self, item: Item) -> None:
        """Take the next frame of the recording."""
        try:
            (REPORT / "frames").mkdir(exist_ok=True)
            self.shoot(f"frames/{self.frames:03}", item_view(item))
            self.frames += 1
        except Exception as error:
            self.data["recording_failure"] = f"A frame is missing: {error}"

    def record(self) -> None:
        """Make the recording from the frames. Show each frame for two seconds."""
        if not self.frames:
            self.data["recording_failure"] = self.data["recording_failure"] or "The run took no frames."
            return
        command = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", "1/2", "-i", str(REPORT / "frames/%03d.png"),
                   "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-r", "10", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                   str(REPORT / RECORDING)]
        try:
            _ = subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=True,
                               timeout=manifest.wait_seconds())
            self.data["recording"] = RECORDING
        except subprocess.CalledProcessError as error:
            self.data["recording_failure"] = f"ffmpeg failed: {cast(str, error.stderr).strip()}"
        except (OSError, subprocess.SubprocessError) as error:
            self.data["recording_failure"] = str(error)


def original_words(owner: staff.StaffRow, mapping: owner_mapping.OwnerMapping) -> dict[str, tuple[str, str]]:
    """Read the titles and descriptions before the move changes the plan documents."""
    transfer = owner_transfer.Transfer(owner, mapping)
    # The transfer module keeps these text rules private. Use the same functions before it writes the plan.
    transfer_title = cast(Callable[[str], str], getattr(owner_transfer, "_title"))
    phase_body = cast(Callable[[str], str], getattr(owner_transfer, "_phase_body"))
    goal = cast(Callable[[str], str], getattr(owner_transfer, "_goal"))
    sections = {plan: plan_history.pending_phase_sections(transfer.entries[plan].path.read_text()) for plan in transfer.plans}
    limit = conf.read_or_repository("the_list", missing_keys_from_repository=True).whole("max_chars.title")
    expected: dict[str, tuple[str, str]] = {}
    for key, entry in transfer.entries.items():
        words, result = entry.words, transfer.results[key]
        if isinstance(result, owner_mapping.StyleTeamItem):
            expected[key] = ("Style tickets", "")
            continue
        if isinstance(result, (owner_mapping.NewProposal, owner_mapping.MakePlan)):
            title = transfer_title(words)
        else:
            title = words if len(words) <= limit else words[:limit - 1].rstrip() + "…"
        description = words if title != words and not isinstance(result, owner_mapping.MakePlan) else ""
        if key in transfer.lines:
            description = words
            if entry.phase:
                section = sections[transfer.lines[key]][entry.phase]
                description = goal(phase_body(section))
            extras = (transfer.entries[extra].words for extra in transfer.extras.get(key, ()))
            description = "\n\n".join(filter(None, (description, *extras)))
        expected[key] = (title, description)
    return expected


class BoxRun:
    """Parts (b) to (e) on one copy."""

    def __init__(self, revision: str, owner_failures: Sequence[str], stays: Sequence[int]) -> None:
        self.owner_failures: Sequence[str] = owner_failures
        self.stays: Sequence[int] = stays
        self.data: FullRun = deepcopy(EMPTY_FULL_RUN)
        self.data["revision"] = revision
        self.data["started"] = the_list.now().isoformat()
        self.data["outbox"] = OUTBOX.name
        self.data["stays"] = staying_faults(stays, {})
        for part in self.data["parts"]:
            part["failures"] = ["The run ended before this part."]
        self.programs: BoxPrograms = BoxPrograms(IndependentServer())
        self.camera: Camera = Camera(self.programs.server, self.data)
        self.keeper: staff.StaffId = staff.list_keeper_id()
        self.original: dict[str, backup.Entries] = {}

    def save(self) -> None:
        write_text_atomic(REPORT / "full.json", json.dumps(self.data, ensure_ascii=False, indent=1) + "\n")

    def part(self, key: str, action: Callable[[list[str]], None]) -> None:
        """Run one part and save its result. A failure does not stop the parts after it."""
        row = next(part for part in self.data["parts"] if part["key"] == key)
        row["failures"] = ["The run ended during this part."]
        self.save()
        failures: list[str] = []
        started = time.monotonic()
        try:
            action(failures)
            row["state"] = "failed" if failures else "passed"
        except NotRun as error:
            failures.append(str(error))
        except Exception as error:
            failures.append(str(error) or type(error).__name__)
            row["state"] = "failed"
        row["failures"] = failures
        if row["state"] != "not run":
            row["seconds"] = time.monotonic() - started
        print(f"{row['state']}: {key}", *failures, sep="\n  ", flush=True)
        self.save()

    def need_new_list(self) -> None:
        if admission.is_stopped():
            raise NotRun("The List is stopped.")
        if list_settings.read_model(list_records.folder(self.keeper)) is not list_settings.Model.NEW:
            raise NotRun("The List uses the old model, because the move to the new work queue did not pass.")

    def recovery(self, failures: list[str]) -> None:
        """Do the cutover and give the old List back. The records of the copy must stay equal."""
        names = [row.name for row in staff.local_snapshot().rows]
        failures.extend(find_test_records(records().values(), names, CLOCK_OFFSET))
        try:
            self.programs.server.start()
            status, text = captured(lambda: cutover.run(checkout_revision(), REPORT / "recovery", self.programs))
            if status:
                failures.extend(cutover_faults(text) or ["The move to the new work queue failed in the rehearsal."])
            if admission.is_stopped():
                started = time.monotonic()
                status, text = captured(lambda: cutover.restore(self.programs))
                if status:
                    failures.append("The restore failed. " + " ".join(text.split()))
                else:
                    self.data["restore_seconds"] = time.monotonic() - started
        finally:
            self.programs.server.stop()
        after = content()
        if changed := [name for name, data in self.original.items() if after[name] != data]:
            failures.append(f"The restore did not give back the same data in these stores: {', '.join(changed)}.")
        if admission.is_stopped():
            failures.append("The List is still stopped after the restore.")

    def cutover(self, failures: list[str]) -> None:
        """Do the real cutover on the unchanged records and release the List."""
        if admission.is_stopped():
            raise NotRun("The rehearsal left the List stopped.")
        if content() != self.original:
            raise NotRun("The rehearsal did not give back the copied records.")
        before = records()
        self.programs.server.start()
        status, text = captured(lambda: cutover.run(checkout_revision(), REPORT, self.programs))
        plan: list[PlanEntry] = []
        moved = not status
        if status:
            failures.extend(cutover_faults(text) or ["The move to the new work queue failed."])
        else:
            status, words = captured(cutover.release)
            text += words
            if status:
                failures.append("The release failed. " + " ".join(words.split()))
        self.data["stop"] = stop_steps(text, list_stop.read_settings().drain_limit)
        if moved:
            plan = cast(list[PlanEntry], json.loads((REPORT / "plan.json").read_text(encoding="utf-8")))
            counts = Counter(reason for row in plan for reason in row["reasons"])
            self.data["change_counts"] = {reason.name: counts[reason.name] for reason in ChangeReason}
            self.data["lost_blocked"] = lost_blocked(plan, before)
        after = records()
        self.data["watched"] = [watched_item(number, plan, before, after) for number in WATCHED]

    def show_new_list(self) -> None:
        """Take the pictures of the List after the cutover."""
        try:
            self.need_new_list()
            self.camera.take("full-studio", "The Studio page after the move to the new work queue.", studio_view)
            working = [item for _, item in sorted(records().items()) if isinstance(shown_step(item), WorkStep)]
            need(bool(working), "No Working item has a step.")
            self.camera.take("full-item", f"Item {working[0].number} is Working. The page shows its step.",
                             item_view(Item(self.keeper, working[0].id)))
        except NotRun:
            return
        except Exception as error:
            self.data["pictures"].append({"file": "full-item.png", "caption": f"There is no picture. {error}"})
        self.save()

    def owner_move(self, failures: list[str]) -> None:
        """Move the owner of item 1103 and one more owner that has queue entries."""
        failures.extend(self.owner_failures)
        self.need_new_list()
        members = staff.local_snapshot()
        item = records().get(OWNER_ITEM)
        first = members.by_id(item.owner) if item and not isinstance(item.owner, list_records.UnassignedOwner) else None
        others = [row for row in members.rows if row != first and not row.awaits_legacy_removal
                  and not unit_queue_map.moved(row.id) and unit_queue.read_items(row.id)]
        # An owner with saved marks gives a better test.
        others.sort(key=lambda row: (not owner_mapping.mapping_path(row.id).exists(), row.id))
        if first is None:
            failures.append(f"Item {OWNER_ITEM} has no owner in the staff of the copy.")
        if not others:
            failures.append("No other owner has queue entries.")
        moved: list[staff.StaffRow] = []
        entries = 0
        for row in filter(None, (first, *others[:1])):
            try:
                entries += self.move(row)
                moved.append(row)
            except Exception as error:
                failures.append(f"{row.name}: {error}")
        if moved and not entries:
            failures.append("No owner had work to move.")
        if moved:
            self.camera.take("full-queue", f"The queue of {moved[0].name} after the owner move.", queue_view(moved[0].id))

    def move(self, row: staff.StaffRow) -> int:
        """Review and move one owner with the owner's own programs. Give the number of its entries."""
        if unit_queue_map.moved(row.id):
            raise Failed("The owner already uses the List.")
        owner = ScriptedRole(row)
        print(owner.tool("read", row.id, program=MAPPING).stdout, flush=True)
        unmarked = [entry.entry.key for entry in owner_mapping.load(row.id).reviewed
                    if isinstance(entry.review, owner_mapping.NotReviewed)]
        add_ons = [key for key in unmarked if key.startswith(f"{owner_mapping.Source.ADD_ON}-")]
        others = [key for key in unmarked if key not in add_ons]
        if others:
            _ = owner.tool("mark", row.id, *others, "keep", program=MAPPING)
        if add_ons:
            _ = owner.tool("mark", row.id, *add_ons, "keep", "--recommend", "queue: The full run keeps it.",
                           "--done-when", "The work is done.", program=MAPPING)
        print(owner.tool("show", row.id, program=MAPPING).stdout, flush=True)
        mapping = owner_mapping.load(row.id)
        expected = original_words(row, mapping)
        dropped: list[str] = []
        for entry in mapping.reviewed:
            result = mapping.results[entry.entry.key]
            if isinstance(result, owner_mapping.NotMoved):
                dropped.append(f"{entry.entry.words} — {result.reason}")
        move: OwnerMove = {"owner": row.name, "entries": len(mapping.reviewed), "kept": len(mapping.reviewed) - len(dropped),
                           "dropped": dropped, "marked_by_run": len(unmarked), "made": []}
        self.data["owner_moves"].append(move)
        try:
            _ = owner.tool("run", row.id, program=TRANSFER)
            _ = owner.tool("release", row.id, program=TRANSFER)
        except Exception as error:
            # The parts after this one need a List that is not stopped.
            if admission.is_stopped():
                try:
                    _ = owner.tool("restore", row.id, program=TRANSFER)
                except Exception as second:
                    raise Failed(f"{error} The restore also failed. {second}") from error
            raise
        report = owner_transfer.report_path(row.id).with_suffix(".json")
        data = cast(MoveData, json.loads(report.read_text(encoding="utf-8")))
        errors: list[str] = []
        for made in data["entries"]:
            if not made["made"]:
                continue
            title, description = expected[made["entry"]["key"]]
            for number in made["items"]:
                move["made"].append(number)
                item = list_records.load(self.keeper, f"L{number}")
                for field, before, after in (("title", title, item.title), ("Description", description, item.description)):
                    if before != after and (before or field == "title"):
                        start = max(0, len(commonprefix((before, after))) - 30)
                        excerpt = slice(start, start + 100)
                        errors.append(f"L{number} {field} changed from {before[excerpt]!r} to {after[excerpt]!r}.")
        if errors:
            raise Failed(" ".join(errors))
        return move["entries"]

    def role(self, _failures: list[str]) -> None:
        """Take one Bug from its start to Delivered with the agent tools."""
        self.need_new_list()
        producer, unit = proof_roles()
        try:
            added = producer.tool("add", "--source", "full run", "--title", ITEM_TITLE, "--item-type", "Bug",
                                  "--owner", unit.row.id, "--next-step", "The unit reads the item.",
                                  "--done-when", "The full run ends.")
            item = Item(producer.row.id, added.stdout.split()[-1])
            self.check(item, ItemState.NEW, NoStep.ABSENT)
            # The place at the top lets the unit take this item before its other work.
            _ = unit.tool("queue", item.identity, "--top")
            self.check(item, ItemState.QUEUED, NoStep.ABSENT)
            taken = unit.tool("take", item.identity)
            need(item.record.state is ItemState.WORKING, f"The unit did not take the item. {taken.stdout.strip()}")
            self.check(item, ItemState.WORKING, WorkStep.WRITING)
            self.camera.take("full-working", f"{item.identity} at Working.", item_view(item))
            for step in CODE_STEPS:
                event = StepStarted(f"full-run-{step}", item.record.working_count, "full_run", unit.row.name, step,
                                    the_list.now())
                _ = the_list.record_step(item.keeper, item.identity, event, source=unit.row.name)
                self.check(item, ItemState.WORKING, step)
            _ = producer.tool("deliver", "--id", item.identity, "--source", "nate", "--how", "Read the item page.",
                              "--where", "The List page.", "--proof", "The full run checked each step.")
            self.check(item, ItemState.DELIVERED, NoStep.ABSENT)
            self.camera.take("full-delivered", f"{item.identity} at Delivered.", item_view(item))
        finally:
            self.camera.record()

    def check(self, item: Item, state: ItemState, step: WorkStep | NoStep) -> None:
        """Check the state and the step of the item. Take a frame of its page."""
        record = item.record
        found = shown_step(record)
        need(record.state is state and found is step,
             f"{item.identity} must be {state} with the step {step}. It is {record.state} with the step {found}.")
        self.camera.frame(item)

    def follow_up(self, _failures: list[str]) -> None:
        """Start the daily scan and let the scheduled job do its first run."""
        self.need_new_list()
        producer = ScriptedRole(the_list.list_producer_row(staff.snapshot()))
        words = producer.tool("start", program=SCAN).stdout.split()
        need(bool(words), "The daily scan has no Scheduled item.")
        errors = ""

        def finished() -> bool:
            nonlocal errors
            errors = producer.tool("fire-scheduled", "--interval-seconds", "60").stderr.strip()
            state = workflow_scan_job.read_state(list_records.folder(self.keeper))
            schedule = list_records.load(self.keeper, words[-1]).schedule
            pending = schedule.next_run() if isinstance(schedule, list_records.ScheduledSeries) else None
            due = isinstance(pending, list_records.SeriesRun) and pending.run.start <= the_list.now()
            return isinstance(state, workflow_scan_job.ScanState) and bool(state.days) and not state.groups and not due

        try:
            wait_for("The daily scan did not end.", finished)
        except Failed as error:
            raise Failed(f"{error} {errors}".strip()) from error
        state = workflow_scan_job.read_state(list_records.folder(self.keeper))
        assert isinstance(state, workflow_scan_job.ScanState)
        result = f"The daily follow-up has {state.days[-1].findings} findings and {len(state.bugs)} Bugs."
        print(result, flush=True)
        self.camera.take("full-follow-up", result, item_view(Item(self.keeper, words[-1])))

    def run(self) -> int:
        self.save()
        admission.prepare()
        # The first start of the server can write to a store. The rehearsal must not see that write as a change.
        with continue_after("The first start of the page server failed"):
            self.programs.server.start()
        self.programs.server.stop()
        self.original = content()
        with continue_after("The run did not read the faults that stay"):
            self.data["stays"] = staying_faults(self.stays, records())
        with continue_after("The run did not read the producer that gets the Go"):
            self.data["producer"] = producer_name(records().get(OWNER_ITEM), staff.local_snapshot())
        try:
            self.part("recovery", self.recovery)
            self.part("cutover", self.cutover)
            self.show_new_list()
            self.part("owner_move", self.owner_move)
            self.part("role", self.role)
            self.part("follow_up", self.follow_up)
        finally:
            try:
                with continue_after("The browser did not end"):
                    self.camera.close()
            finally:
                self.programs.server.stop()
        print("Outbox:", dict(Counter(line["program"] for line in outbox())), flush=True)
        self.data["ended"] = the_list.now().isoformat()
        self.save()
        return int(any(part["state"] != "passed" for part in self.data["parts"]))


def main(arguments: Sequence[str]) -> int:
    if not SEALED.is_dir():
        print("Start the full run with list_copy.py full.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="Run parts (b) to (e) in the box.")
    _ = parser.add_argument("--revision", required=True)
    _ = parser.add_argument("--owner-failure", action="append", default=[])
    _ = parser.add_argument("--stays", action="append", type=int, default=[])
    options = parser.parse_args(arguments)
    # Only the installed path has the outbox sender.
    with patch.object(session_send, "SEND_SCRIPT", INSTALLED / "scripts/message/send.py"):
        return BoxRun(cast(str, options.revision), cast(list[str], options.owner_failure),
                      cast(list[int], options.stays)).run()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
