"""Run the daily List workflow scan and resume interrupted writes."""
from __future__ import annotations

if __name__ == "__main__":
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root:
        exec(_package_root.read(), {"__file__": _package_root.name})

import argparse
import json
import signal
import sys
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from enum import Enum, auto
from pathlib import Path
from types import FrameType
from typing import TypedDict, cast

from scripts.lib import conf, file_lock, operation_deadline
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lib.user_zone import user_zone
from scripts.list_stop.admission import admitted
from scripts.production import list_records, list_settings, record_store, repeat_rule, staff, the_list
from scripts.production import update_registration, workflow_scan
from scripts.production.list_records import (
    ItemChange, ItemState, ItemType, ListError, ListItem, ScheduledRun, ScheduledSeries, SeriesRun,
)
from scripts.production.scan_days import DayResult, ScanEnd, decide, with_result

_STATE = ".workflow-scan.json"
_LOCK = ".workflow-scan.lock"
_STATE_ERRORS = (OSError, ValueError, LookupError, TypeError, RecursionError)

_SOURCE = "Workflow scan"
_TITLE = "Check List items against the workflow rules"
_INSTRUCTIONS = "Check the List each day. File one Bug for each cause. Add new item numbers to the same Bug."
_FAULTS = {
    "unreadable": "The scan cannot read the List record.",
    "no_type": "The List item has no recorded type.",
    "state": "The workflow does not allow this start state.",
    "step": "The workflow does not allow this step.",
    "step_missing": "The item is Working but has no current step.",
    "mark": "The workflow file does not define this mark.",
}
_TASK_TITLE = "Remove the daily workflow scan from the List"
_TASK = (
    "Remove only the daily scan. Keep the workflow rules and the other List operations.\n"
    "In scripts/production/, remove workflow_scan.py, workflow_scan_job.py and scan_days.py.\n"
    "Remove test_workflow_scan.py, test_workflow_scan_job.py and test_scan_days.py from that folder.\n"
    "Remove only the scan code and tests from the_list.py, workflow.py and test_workflow.py.\n"
    "Remove the workflow_scan keys from config/the_list.conf.\n"
    "Update docs/as-built/the-list.md and docs/as-built/staff-accessors.md.\n"
    "Check that other Scheduled items still run. Report the result to nate."
)
_REPORT = "The daily workflow scan ended after {days} clean days. Task L{task} covers removal of the scan."
_QUESTION = "Should the daily workflow scan continue?"
_CONTEXT = ("The scan started {elapsed} days ago. It has not reached {limit} clean days. "
            "The scan will continue until it reaches that limit unless you ask us to stop it.")
_BUG_TITLES = {
    "unreadable": "Fix: Some List records cannot be read",
    "no_type": "Fix: Some items have no recorded type",
    "state": "Fix: Some items have a start state that the workflow does not allow",
    "step": "Fix: Some Working items have a step that the workflow does not allow",
    "step_missing": "Fix: Working items have no current step",
    "mark": "Fix: Some items have a mark that the workflow does not define",
}
_BUG = "{reason} The cause is {cause}. Check {items}."
_ADDED = "{day} — {reason} The scan found {cause} on {items}."
_RESULT = "{day} — The scan found {count} workflow faults."
_ONE_RESULT = "{day} — The scan found one workflow fault."


class NoScan(Enum):
    ABSENT = auto()


@dataclass
class ScanState:
    scheduled: int
    started: date
    days: tuple[DayResult, ...] = ()
    bugs: dict[str, int] = field(default_factory=dict)
    task: int = 0
    question: int = 0
    ended: bool = False
    # Each group stays pending until its Bug write succeeds.
    run: int = 0
    groups: dict[str, list[int]] = field(default_factory=dict)
    seen: dict[str, list[int]] = field(default_factory=dict)

    def save(self, folder: Path) -> None:
        write_text_atomic(folder / _STATE, json.dumps(asdict(self), default=str) + "\n", new_file_mode=0o600)


class _SavedDay(TypedDict):
    day: str
    findings: int


class _SavedScan(TypedDict):
    scheduled: int
    started: str
    days: list[_SavedDay]
    bugs: dict[str, int]
    task: int
    question: int
    ended: bool
    run: int
    groups: dict[str, list[int]]
    seen: dict[str, list[int]]


def read_state(folder: Path) -> ScanState | NoScan:
    try:
        data = cast(_SavedScan, json.loads((folder / _STATE).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoScan.ABSENT
    if type(data["scheduled"]) is not int or data["scheduled"] < 1:
        raise ValueError("invalid Scheduled item number")
    if any(type(data[key]) is not dict for key in ("bugs", "groups", "seen")):
        raise ValueError("invalid scan causes")
    days = tuple(DayResult(date.fromisoformat(row["day"]), row["findings"]) for row in data["days"])
    return ScanState(data["scheduled"], date.fromisoformat(data["started"]), days, data["bugs"], data["task"],
                     data["question"], data["ended"], data["run"], data["groups"], data["seen"])


def _owner(settings: conf.ConfigRead) -> staff.StaffId:
    name = settings.text("workflow_scan.owner")
    row = staff.snapshot().resolve_member_reference(name)
    if not isinstance(row, staff.StaffRow):
        raise ListError(f"Cannot resolve workflow_scan.owner={name}")
    return row.id


def _item(store: record_store.NumberedRecords, state: ScanState, owner: staff.StaffId,
          title: str, changes: the_list.ItemChanges, *, cause: str = "") -> ListItem:
    task = changes.get("item_type") is ItemType.TASK
    if cause:
        number = state.bugs.get(cause, 0)
    else:
        number = state.task if task else state.scheduled
    if number and store.path(f"L{number}").is_file():
        return list_records.load(store.owner, f"L{number}")

    def reserve(chosen: int) -> None:
        if cause:
            state.bugs[cause] = chosen
            state.seen[cause] = state.groups[cause]
        elif task:
            state.task = chosen
        else:
            state.scheduled = chosen
        state.save(store.folder())

    operation_deadline.check()
    return the_list.add(store.owner, title, owner=owner, source=_SOURCE, requested_by=store.owner,
                        changes=changes, before_save=reserve,
                        number=the_list.ReservedNumber(number) if number else the_list.NextNumber.AVAILABLE)


def start(keeper: staff.StaffId) -> ListItem | NoScan:
    store = list_records.item_store(keeper)
    folder = store.folder()
    if list_settings.read_model(folder) is list_settings.Model.OLD:
        return NoScan.ABSENT
    with exclusive(folder / _LOCK):
        state = read_state(folder)
        moment = the_list.now().astimezone(user_zone())
        if isinstance(state, NoScan):
            state = ScanState(0, moment.date())
        elif store.path(f"L{state.scheduled}").is_file():
            return list_records.load(keeper, f"L{state.scheduled}")
        series = ScheduledSeries(ScheduledRun(moment, _INSTRUCTIONS), repeat_rule.parse("FREQ=DAILY"),
                                 list_records.series_run_limit())
        return _item(store, state, _owner(conf.read("the_list")), _TITLE,
                     {"item_type": ItemType.SCHEDULED, "description": _INSTRUCTIONS, "schedule": series})


def _numbers(numbers: list[int]) -> str:
    return ", ".join(f"L{number}" for number in numbers)


def _bug(store: record_store.NumberedRecords, state: ScanState, owner: staff.StaffId,
         cause: str, numbers: list[int], moment: datetime) -> None:
    fault = cause.partition("/")[0]
    reason = _FAULTS[fault]
    description = _BUG.format(reason=reason, cause=cause, items=_numbers(numbers))
    bug = _item(store, state, owner, _BUG_TITLES[fault],
                {"item_type": ItemType.BUG, "description": description}, cause=cause)
    if bug.state is ItemState.CLOSED:
        state.seen[cause] = []
        state.save(store.folder())
        operation_deadline.check()
        _ = the_list.reopen(store.owner, bug.id, source=_SOURCE)
    added = sorted(set(numbers).difference(state.seen.get(cause, ())))
    if added:
        note = _ADDED.format(day=moment.astimezone(user_zone()).date(), reason=reason, cause=cause, items=_numbers(added))
        with store.locked():
            current = list_records.load(store.owner, bug.id)
            if not any(entry.source == _SOURCE and entry.what == note for entry in current.log):
                operation_deadline.check()
                entry = ItemChange(the_list.now(), note, _SOURCE)
                the_list.save_item(store, replace(current, updated=entry.time, log=(*current.log, entry)))


def _ask(store: record_store.NumberedRecords, state: ScanState, owner: staff.StaffId,
         moment: datetime, limit: int) -> None:
    from scripts.review_links import answer_sources

    members = staff.snapshot()
    folder = record_store.default_question_folder(owner)
    with (update_registration.wrap_question_locks(owner, wait=False),
          update_registration.question_numbers(wait=False) as numbers):
        # A stop can leave the exchange key reserved without its List item.
        operation_deadline.check()
        path = the_list.allocate_question(owner, members)
        state.question = int(path.stem[1:])
        state.save(store.folder())
        identity = numbers.next_id(folder)
        elapsed = (state.days[-1].day - state.started).days
        item = update_registration.OutstandingItem(since=moment.astimezone(UTC).isoformat(timespec="minutes"),
            text=_QUESTION, question=_CONTEXT.format(elapsed=elapsed, limit=limit), asked_by=owner, review_id=identity)
        record = update_registration.QuestionRecord(path, owner, owner, item, "open")
        operation_deadline.check()
        with numbers.write(path, identity, owner, folder=folder, new_record=True):
            answer_sources.create_question(record, members)


class _ScanExpired(BaseException):
    """A load error handler must let the scan timer interrupt a record read."""


def _expire(signum: int, frame: FrameType | None) -> None:
    del signum, frame
    raise _ScanExpired


def _scan(keeper: staff.StaffId) -> tuple[workflow_scan.Finding, ...]:
    # The upkeep process runs on the main thread. Preserve an earlier alarm.
    seconds = operation_deadline.remaining()
    outer, interval = signal.getitimer(signal.ITIMER_REAL)
    if threading.current_thread() is threading.main_thread() and not 0 < outer <= seconds:
        handler = signal.signal(signal.SIGALRM, _expire)
        started = time.monotonic()
        try:
            _ = signal.setitimer(signal.ITIMER_REAL, seconds)
            result = workflow_scan.scan(keeper)
        finally:
            _ = signal.setitimer(signal.ITIMER_REAL, 0)
            _ = signal.signal(signal.SIGALRM, handler)
            if outer:
                _ = signal.setitimer(signal.ITIMER_REAL, max(1e-6, outer - (time.monotonic() - started)), interval)
    else:
        result = workflow_scan.scan(keeper)
    operation_deadline.check()
    return result


def _settle(store: record_store.NumberedRecords, state: ScanState, moment: datetime) -> None:
    identity = f"L{state.scheduled}"
    day = state.days[-1]
    with store.locked():
        item = list_records.load(store.owner, identity)
        series = item.schedule
        if not isinstance(series, ScheduledSeries):
            return
        zone = user_zone()
        due: list[int] = []
        for run in series.runs():
            if run.run.start.astimezone(UTC) > moment.astimezone(UTC) or run.run.start.astimezone(zone).date() > day.day:
                break
            due.append(run.number)
        if not due or due[0] != state.run:
            return
        words = _ONE_RESULT if day.findings == 1 else _RESULT
        entry = ItemChange(moment, words.format(day=day.day, count=day.findings), _SOURCE)
        settled = replace(series.finish_runs(due), run_allowance=series.run_allowance + len(due))
        operation_deadline.check()
        the_list.save_item(store, replace(item, schedule=settled, updated=moment, log=(*item.log, entry)))


def _process(store: record_store.NumberedRecords, state: ScanState, moment: datetime, run: int) -> None:
    folder = store.folder()
    today = moment.astimezone(user_zone()).date()
    if state.run != run or not state.days or state.days[-1].day != today:
        findings = _scan(store.owner)
        state.run = run
        state.groups = {}
        for finding in findings:
            state.groups.setdefault(finding.cause, []).append(finding.number)
        state.seen = {cause: ids for cause, ids in state.seen.items() if cause in state.groups}
        state.days = with_result(state.days, DayResult(today, len(findings)))
        operation_deadline.check()
        state.save(folder)

    settings = conf.read("the_list")
    owner = _owner(settings)
    limit = settings.whole("workflow_scan.clean_days")
    for cause, numbers in tuple(state.groups.items()):
        operation_deadline.check()
        try:
            _bug(store, state, owner, cause, sorted(numbers), moment)
        except (TimeoutError, BlockingIOError):
            raise
        except Exception as error:
            number = state.bugs.get(cause)
            bug = f"Bug L{number}" if number else "Bug"
            _report_error(f"{bug} ({cause})", error)
            continue
        state.seen[cause] = numbers
        del state.groups[cause]
        state.save(folder)
    operation_deadline.check()
    end = decide(state.days, started=state.started, today=today, clean_limit=limit,
                 ask_after=settings.whole("workflow_scan.question_after_days"), asked=bool(state.question))
    if end is ScanEnd.REMOVE or state.task:
        task = _item(store, state, owner, _TASK_TITLE, {"item_type": ItemType.TASK, "description": _TASK})
        state.ended = True
        state.save(folder)
        operation_deadline.check()
        _ = the_list.close(store.owner, f"L{state.scheduled}", _REPORT.format(days=limit, task=task.number),
                           source=_SOURCE, schedule_scope=the_list.ScheduleScope.ALL)
        return
    if end is ScanEnd.ASK or (state.question and not record_store.saved_path_exists(store.path(f"L{state.question}"))):
        _ask(store, state, owner, moment, limit)
    operation_deadline.check()
    _settle(store, state, moment)


def _report_error(subject: str, error: Exception) -> None:
    detail = " ".join(str(error).splitlines())
    print(f"workflow_scan_job: {subject}: {type(error).__name__}: {detail}", file=sys.stderr)


def _scan_item(keeper: staff.StaffId, identity: str) -> bool:
    item = list_records.load(keeper, identity)
    return any(opening.source == _SOURCE and isinstance(opening.what, list_records.FieldChange)
               and opening.what.fields.get("title") == _TITLE for opening in item.log[:1])


def run_due(keeper: staff.StaffId, identity: str, moment: datetime) -> bool:
    """Claim only the scan item. Leave its run due until all writes finish."""
    started = time.monotonic()
    store = list_records.item_store(keeper)
    folder = store.folder()
    try:
        state = read_state(folder)
    except _STATE_ERRORS as error:
        if not _scan_item(keeper, identity):
            return False
        _report_error(str(folder / _STATE), error)
        return True
    if isinstance(state, NoScan) or identity != f"L{state.scheduled}":
        return False
    if list_settings.read_model(folder) is list_settings.Model.OLD:
        return True
    deadline = started + conf.read("the_list").whole("workflow_scan.time_limit")
    # A fresh wait budget at each lock could exceed the shared deadline.
    with (operation_deadline.within(deadline), file_lock.wait_limit(0),
          exclusive(folder / _LOCK, wait=False) as lock):
        if lock is LockResult.BUSY:
            return True
        try:
            state = read_state(folder)
        except _STATE_ERRORS as error:
            _report_error(str(folder / _STATE), error)
            return True
        if isinstance(state, NoScan) or identity != f"L{state.scheduled}":
            return False
        item = list_records.load(keeper, identity)
        if item.state is ItemState.SCHEDULED and isinstance(item.schedule, ScheduledSeries):
            pending = item.schedule.next_run()
            if isinstance(pending, SeriesRun) and pending.run.start.astimezone(UTC) <= moment.astimezone(UTC):
                try:
                    _process(store, state, moment, pending.number)
                except (_ScanExpired, TimeoutError, BlockingIOError):
                    return True
    return True


@admitted
def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("command", choices=("start",))
    _ = parser.parse_args()
    item = start(the_list.list_producer_row(staff.snapshot()).id)
    if isinstance(item, ListItem):
        print(item.id)


if __name__ == "__main__":
    main()
