"""The proof of a family move on the real data of a sealed copy. It runs only in the box:

`list_copy.py run --new-base -- ~/.claude/scripts/lib/py ~/.claude/scripts/production/family_move_proof.py questions`

It ends a move with SIGKILL and recovers it, makes the full move, and proves that the check finds each kind of fault.
Exit 0 only when each check passes.
"""
from __future__ import annotations

import html
import io
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cache
from http.client import HTTPConnection
from http.server import HTTPServer
from threading import Event, Thread
from typing import cast
from urllib.parse import urlencode
from pathlib import Path
from unittest.mock import patch

from scripts.console_text import check as console_text
from scripts.for_you.action import ActionListItem
from scripts.lib import urgency
from scripts.lib.atomic_file import temporary_target
from scripts.lib.showrunner_state import state_root
from scripts.lib.user_zone import user_zone
from scripts.list_copy import manifest
from scripts.list_copy.box import BOX_ADDRESS, OUTBOX, SEALED
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import StopState
from scripts.list_stop.proof import Proof
from scripts.nightly_review import candidates
from scripts.statusline import counts_row
from scripts.production import change_move, change_review, change_routing, delivery_state, investigation, item_changes, list_workflows
from scripts.production import new_records, next_item, obsolete_records, proposal_issue
from scripts.production import family_move, list_exchange, list_records, list_settings, record_store, staff, the_list, update_registration
from scripts.production.item_refs import NoWorkListItem, Visible, WorkListItem
from scripts.production.list_settings import Family, Route
from scripts.review_links import answer_sources, change_browser, change_page, console, for_you, list_page, moved_saves, new_item_dialog, page_frame
from scripts.review_links import decision_items, review_actions, review_events, review_items, review_link, review_page, save_receipts, send_hold, serve, staff_names, studio_page
from scripts.style import style_proposals

CODE = Path(__file__).resolve().parents[2]
APPROVED = SEALED / "work/approved.json"
REQUEST_SECONDS = 120.0


type Snapshot = dict[Path, backup.Entry]


type Checksums = dict[tuple[int, int, int, int, int], backup.Entry]


def snapshot(cache: Checksums) -> Snapshot:
    local = Path.home() / ".local"
    roots = {local / "state", local / "share", *(store.path for store in manifest.read().stores)}
    files: Snapshot = {}

    def visit(path: Path) -> None:
        info = path.lstat()
        mode = info.st_mode
        if stat.S_ISREG(mode):
            key = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
            if key not in cache:
                cache[key] = backup.entry(path)
            files[path] = cache[key]
        elif stat.S_ISLNK(mode) or stat.S_ISDIR(mode):
            files[path] = backup.entry(path)
        else:
            files[path] = {"kind": str(stat.S_IFMT(mode)), "mode": stat.S_IMODE(mode), "content": ""}
        if stat.S_ISDIR(mode):
            for child in path.iterdir():
                visit(child)

    for root in sorted(roots):
        if root not in files and (root.exists() or root.is_symlink()):
            visit(root)
    return files


@dataclass(frozen=True)
class Permitted:
    items: set[Path]
    files: set[Path]
    locks: set[Path]
    kept: set[Path]  # A restore keeps these files.


def with_changes[K, V](baseline: dict[K, V], before: dict[K, V], after: dict[K, V]) -> dict[K, V]:
    """Add only the changes between two snapshots. The files of an earlier stop stay out of the baseline."""
    result = dict(baseline)
    for path in before.keys() | after.keys():
        if before.get(path) == after.get(path):
            continue
        if path in after:
            result[path] = after[path]
        else:
            _ = result.pop(path, None)
    return result


def permitted(plan: family_move.Plan, writes: dict[str, family_move.ItemWrite], point: str) -> Permitted:
    """Use the approved items and the actual order of the planned writes."""
    family = plan.family
    store = list_records.item_store(plan.keeper)
    locks = {state_root() / admission.GATE_LOCK, state_root() / admission.ADMISSION_LOCK}
    if point == "inventory-temp":
        return Permitted(set(), set(), locks, set())
    locks.add(store.lock_path())
    files = {family_move.inventory_path(family), family_move.plan_path(family)}
    if point not in ("item-temp", "first", "last"):
        files.add(family_move.report_path(family))
    if point in ("route", "release"):
        files.add(store.folder() / list_settings.ROUTES_FILE)
    identities = plan.writes
    if point in ("first", "item-temp"):
        identities = (next(iter(writes)),)
    for identity in identities:
        for path in writes[identity].paths:
            if path.name.endswith(".lock"):
                locks.add(path)
            elif point != "item-temp":
                files.add(path)
    items = set[Path]() if point == "item-temp" else {store.path(identity) for identity in identities}
    for path in items | files | locks:
        for parent in path.parents:
            if parent.exists():
                break
            files.add(parent)
    kept = set[Path]()
    if point == "release" and family is Family.CHANGES and plan.delivered:
        kept.add(change_move.seen_path())
        locks.add(change_move.seen_path().with_name(change_routing.SEEN_LOCK))
    return Permitted(items, files, locks, kept)


def compare(proof: Proof, family: Family, step: str, before: Snapshot, current: Snapshot, restored: Snapshot,
            covered: set[Path], allowed: Permitted, temporary: Collection[Path] = (), *, recovery: bool = False) -> None:
    record = admission.read()
    assert record is not None
    named = family_move.backup_files(family)
    items = set[Path]() if recovery else allowed.items
    files = set[Path]() if recovery else allowed.files
    changed: set[Path] = set()
    unexpected: set[Path] = set()
    print(f"PERMITTED {step}: {len(items)} items, {len(files)} other files, {len(allowed.locks)} locks, "
          + f"{len(temporary)} temporary files, stop record, backup {record.backup}, family-moves folder")
    groups: dict[tuple[str, str, bool, bool], list[Path]] = {}
    passed = True
    for path in before.keys() | current.keys():
        if before.get(path) == current.get(path):
            continue
        action = "added" if path not in before else "removed" if path not in current else "changed"
        changed.add(path)
        work = True
        if path == record.backup.parent or path.is_relative_to(record.backup):
            kind = "stop backup"
        elif path == state_root() / admission.STATE_FILE:
            kind = "stop record"
        elif path in allowed.kept:
            kind = "seen entries"
        elif path == named[0].parent:
            kind = "family-moves"
        elif path in allowed.locks and action == "added" and current[path]["kind"] == "file":
            kind = "*.lock"
        elif path in temporary:
            kind = "temporary file"
        else:
            work = False
            if path not in items and path not in files:
                unexpected.add(path)
            kind = next((pattern for pattern in ("list/L*.md", ".list-exchanges/*.saved", "list-question-links/*/Q*")
                         if path.match(pattern)), str(path))
        held = path in covered or path in named
        back = before.get(path) == restored.get(path)
        groups.setdefault((kind, action, held, back), []).append(path)
        if not work and (recovery or not held or not back):
            passed = False
    for (kind, action, held, back), paths in sorted(groups.items()):
        print("FILES", step, kind, action, len(paths), min(paths), "yes" if held else "no", "yes" if back else "no", sep=" | ")
    for path in sorted(unexpected):
        print(f"Unexpected change: {path}")
    for path in sorted(items - changed):
        print(f"Missing item write: {path}")
    proof.check(f"{step} changes only permitted paths", not unexpected and items <= changed, 0)
    proof.check(f"{step} preserves all files outside the backup", passed, 0)


@dataclass(frozen=True)
class StoppedFile:
    path: Path
    original: bytes

    def unchanged(self) -> bool:
        return self.path.is_file() and self.path.read_bytes() == self.original


@dataclass(frozen=True)
class StoppedAnswer(StoppedFile):
    parent: str
    question: list_records.AgentQuestion
    child: int

    def intact(self, keeper: staff.StaffId) -> bool:
        return (self.unchanged()
                and not list_records.item_store(keeper).path(f"L{self.child}").exists()
                and self.question in list_records.load(keeper, self.parent).agent_questions)


ANSWER = "Use Studio for the new work."


def stop_answer(plan: family_move.Plan) -> StoppedAnswer:
    members = staff.authority_snapshot()
    keeper = plan.keeper
    store = list_records.item_store(keeper)
    registered = {row["item"] for row in plan.moved() if row["group"] == "registered"}
    for identity in (*plan.writes, *(row["item"] for row in plan.moved())):
        if identity == "new":
            continue
        item = list_records.load(keeper, identity)
        producer = members.by_id(item.producer)
        if (identity not in registered and item.state is not list_records.ItemState.CLOSED
                and not isinstance(item.owner, list_records.UnassignedOwner) and producer and not producer.awaits_legacy_removal):
            break
    else:
        producer = list_settings.active_keeper()
        assert producer
        item = the_list.add(keeper, "Check the Studio page", owner=producer.id, source="nate", changes={})
    print(f"Found work on {item.id}, in the planned writes: {item.id in plan.writes}", flush=True)
    work = list_records.FoundWork("Fix the link", "The link opens the wrong page.", "The link opens Studio.",
                                  list_records.ItemType.BUG, list_records.FoundWorkAnswer.START, "The reader needs the page.")
    parent = keeper, item.id
    list_settings.write_model(store.folder(), list_settings.Model.NEW)
    question = the_list.found_work(*parent, producer, work, request="proof-ask")
    claim = store.folder() / f".found-work-{item.id}-{question.question_id}"
    try:
        with patch.object(record_store.NumberedRecords, "write", side_effect=InterruptedError):
            _ = the_list.answer_question(*parent, question.question_id, list_records.FoundWorkAnswer.START, ANSWER, "proof-answer")
    except InterruptedError:
        original = claim.read_bytes()
        return StoppedAnswer(claim, original, item.id, question, cast(int, json.loads(original)["number"]))
    raise RuntimeError("The answer did not stop at the claim.")


def recover_answer(keeper: staff.StaffId, item: list_records.ListItem, claim: StoppedAnswer, proof: Proof) -> None:
    # The server admits List feedback recovery only after release. Stop before it delivers other notices.
    with admission.operation(wait=False) as entered:
        assert entered is admission.Admission.ADMITTED
        list_page.recover_pending(review_link.review_root(), stopping=lambda: True)
    child = list_records.load(keeper, f"L{claim.child}")
    the_list.recover_found_answers()
    saved = list_records.load(keeper, claim.parent)
    answer = saved.agent_questions[-1].status
    source = f"Found work on {item.id} {claim.question.question_id}"
    children = [row.id for row in the_list.records(keeper, include_closed=True) if row.log and row.log[0].source == source]
    proof.check("startup recovery and retry keep one child, the answer and the moved history",
                not claim.path.exists() and children == [child.id] and isinstance(answer, list_records.AgentQuestionAnswer)
                and answer.words == ANSWER and answer.number == child.number and saved.filed_exchanges == item.filed_exchanges, 0)


FAULT = "The page still opens the wrong item."
VERDICT = f"not works: {FAULT}"


def verdict_words(item: list_records.ListItem, key: str) -> tuple[str, tuple[str, ...]]:
    details = item.record_details.get(key, {}).get("verdict", {})
    events: list[str] = []
    for entry in item.log:
        extra = dict(entry.extra_keys)
        if extra.get("change") == key and str(extra.get("request")).startswith(change_review.LIST_VERDICT_MARK):
            events.append(str(entry.what))
    return cast(dict[str, str], details).get("words", ""), tuple(events)


@dataclass(frozen=True)
class StoppedVerdict(StoppedFile):
    identity: str
    key: str
    table: Path
    table_bytes: bytes

    def intact(self, keeper: staff.StaffId) -> bool:
        item = list_records.load(keeper, self.identity)
        return (self.unchanged() and self.table.read_bytes() == self.table_bytes
                and verdict_words(item, self.key) == ("", ()))


# Other checks use these changes.
RESERVED_CHANGES = frozenset({"hana/A1", "hana/D1", "linus/C2045", "linus/C1872", *(f"linus/C{n}" for n in range(4129, 4137))})


def stop_verdict(plan: family_move.Plan) -> StoppedVerdict:
    root = review_link.review_root()
    status = change_page.DeliveryStatus(root)
    for row in plan.moved():
        key = row["key"]
        if not row["open"] or key in RESERVED_CHANGES:
            continue
        item = list_records.load(plan.keeper, row["item"])
        if item.state is list_records.ItemState.CLOSED or isinstance(item.owner, list_records.UnassignedOwner):
            continue
        path = Path(row["path"])
        number = key.partition("/")[2]
        cleanup = change_review.PendingVerdictCleanup.for_row(root, path, number)
        if cleanup.intent.exists() or verdict_words(item, key) != ("", ()):
            continue
        snapshot = change_review.review_snapshot(path)
        cells = next(entry for entry in snapshot.pending if entry["#"] == number)
        if (cells.get(change_review.ITEM) != item.id or change_review.LIST_VERDICT_MARK in cells.get("Review log", "")
                or change_review.current_verdict(cells).kind is not change_review.ChangeVerdictKind.NONE):
            continue
        routing = change_page.list_routing({path: snapshot})
        assignment = routing.owner_and_production(path, cells)
        if isinstance(assignment.owner, change_routing.UnroutedChange) or not isinstance(assignment.production, Path):
            continue
        page = change_page.AssignedReviewPage(path, assignment.production, (number,), secrets.token_urlsafe(), assignment.owner)
        target = change_page.LinkedChange(plan.keeper, item.id, item.owner, item.producer)
        body = urlencode(dict(row=number, token=page.token, outcome="not works", feedback=FAULT))
        original = path.read_bytes()

        class TableWriteStopped(Exception):
            pass

        try:
            with (change_page.linked_change_actions(target),
                  patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()),
                  patch.object(change_review, "prepared_replacement", side_effect=TableWriteStopped)):
                _ = change_page.submit(page, body, status, defer_verdict_cleanup=True)
        except TableWriteStopped:
            saved = StoppedVerdict(cleanup.intent, cleanup.intent.read_bytes(), item.id, key, path, original)
            assert change_review.PendingVerdictCleanup.load(saved.path).verdict == VERDICT and saved.intact(plan.keeper)
            return saved
        raise RuntimeError(f"The verdict for {key} did not stop at the table write.")
    raise RuntimeError("The plan has no open change for the stopped verdict.")


def recover_verdict(keeper: staff.StaffId, saved: StoppedVerdict, proof: Proof) -> None:
    root = review_link.review_root()

    def recover() -> None:
        with admission.operation(wait=False) as entered:
            assert entered is admission.Admission.ADMITTED
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()):
                change_page.recover_pending(change_page.DeliveryStatus(root))

    recover()
    # The verdict stopped before its write. Its words stay in the send hold, which this program does not use.
    proof.check(f"startup recovery removes the unfinished verdict for {saved.key} and saves no part of it on {saved.identity}",
                verdict_words(list_records.load(keeper, saved.identity), saved.key) == ("", ()) and not saved.path.exists()
                and saved.table.read_bytes() == saved.table_bytes, 0)
    cache: Checksums = {}
    before = snapshot(cache)
    recover()
    proof.check("a second recovery changes no file", snapshot(cache) == before and not saved.path.exists()
                and saved.table.read_bytes() == saved.table_bytes, 0)


@dataclass(frozen=True)
class AskedChange:
    """An open change with a question of nate. Both orders for it went out before the move."""
    key: str
    page: change_page.AssignedReviewPage
    question_id: str
    orders: tuple[tuple[staff.StaffId, str], ...]


def question_orders(keeper: staff.StaffId, moment: datetime, *hours: int) -> tuple[tuple[staff.StaffId, str], ...]:
    """Run the reminder job at each hour after the moment. Keep each order and send nothing."""
    sent: list[tuple[staff.StaffId, str]] = []

    def record(target: staff.StaffRow, text: str, *, urgent: bool, once_key: str) -> None:
        assert urgent and text
        sent.append((target.id, once_key))

    store, members = list_records.item_store(keeper), staff.snapshot()
    with patch.object(the_list, "_send_assignment_notice", side_effect=record):
        for hour in hours:
            with patch.object(the_list, "now", return_value=moment + timedelta(hours=hour)):
                the_list.remind_unanswered_questions(store, members)
    return tuple(sent)


def ask_change(plan: family_move.Plan, stopped: str, *, closed: bool) -> AskedChange:
    """Put a sent question of nate on the last open change that can take one, on an open or a Closed item."""
    status = change_page.DeliveryStatus(review_link.review_root())
    members = staff.snapshot()
    for row in reversed(plan.moved()):
        key, path = row["key"], Path(row["path"])
        number = key.partition("/")[2]
        if (not row["open"] or key in (stopped, ANSWERED_CHANGE, "hana/A1", "hana/D1") or row["item"] in ("new", "L5698")
                or sum(other["item"] == row["item"] for other in plan.moved()) != 1):
            continue
        item = list_records.load(plan.keeper, row["item"])
        snapshot = change_review.review_snapshot(path)
        cells = next((entry for entry in snapshot.pending if entry["#"] == number), None)
        if (cells is None or cells.get("Verdict") or cells.get(change_review.ITEM) != item.id
                or (item.state is list_records.ItemState.CLOSED) is not closed or not item.producer
                or item.parked_until is not list_records.NoTimestamp.UNSET):
            continue
        assignment = change_page.list_routing({path: snapshot}).owner_and_production(path, cells)
        unit = members.by_id(staff.StaffId(cells.get("Producer", "")))
        if (isinstance(assignment.owner, change_routing.UnroutedChange) or not isinstance(assignment.production, Path)
                or unit is None or unit.id == item.producer or unit not in staff.active(members, unit.kind)):
            continue
        page = change_page.AssignedReviewPage(path, assignment.production, (number,), secrets.token_urlsafe(), assignment.owner)
        slots = status.slots(page, number)
        if not isinstance(slots.question, change_page.NoQuestion):
            continue
        identity = secrets.token_hex(12)
        question = change_page.OpenQuestion(identity, "Which color does this change use?", change_page.NoDelivery())
        with status.locked():
            status.write_slots(page, number, replace(slots, question=question), new_handoff=True)
        orders = question_orders(plan.keeper, the_list.now(), 1, 2)
        found = tuple(order for order in orders if identity in order[1])
        assert [target for target, _ in found] == [item.producer, unit.id], orders
        print(f"The question on {key} ({item.id}, {item.state}) sent its two orders before the move.", flush=True)
        return AskedChange(key, page, identity, found)
    raise RuntimeError(f"The plan has no open change for a new question on {'a Closed' if closed else 'an open'} item.")


def check_question_orders(keeper: staff.StaffId, asked: AskedChange, proof: Proof) -> None:
    """Follow the questions on a moved change until an answer or a verdict ends them."""
    status, number = change_page.DeliveryStatus(review_link.review_root()), asked.page.rows[0]
    targets = [target for target, _ in asked.orders]

    def ask(words: str) -> str:
        delivery = status.ask(asked.page, number, words)
        assert isinstance(delivery, change_page.QuestionDelivery)
        return delivery.question_id

    def answer(identity: str) -> None:
        words = "It uses the blue color."
        with patch.object(console_text, "settle", return_value=console_text.Settled(words)):
            _ = status.save_question_answer(asked.page, number, identity, words)

    def waiting() -> list[str]:
        orders = the_list.due_change_question_orders(list_records.item_store(keeper), staff.snapshot(),
                                                     the_list.now() + timedelta(days=2))
        return [order.question.question_id for order in orders]

    # A change with no item in its table has receipts with the change key.
    receipts = list_records.item_store(keeper).folder() / ".question-reminders"
    saved = sorted(receipts.glob(f"*-{asked.question_id}-*"))
    moved = [path.rename(path.with_name(asked.key.replace("/", "-") + path.name[path.name.index("-"):])) for path in saved]
    later = question_orders(keeper, the_list.now(), 72)
    proof.check(f"receipts with the key {asked.key} also stop a second order, and the job keeps them",
                len(saved) == 2 and not any(asked.question_id in name for _, name in later)
                and all(path.exists() for path in (*saved, *moved)), 0)
    answer(asked.question_id)
    second = ask("Which shape does this change use?")
    proof.check(f"a new question on the moved {asked.key} waits for its orders", second in waiting(), 0)
    orders = [order for order in question_orders(keeper, the_list.now(), 1, 2, 3) if second in order[1]]
    proof.check(f"the new question on {asked.key} sends one order to the producer and one to the unit",
                [target for target, _ in orders] == targets, 0)
    answer(second)
    third = ask("Which size does this change use?")
    proof.check(f"the next question on {asked.key} waits for its orders", third in waiting(), 0)
    _ = change_review.record_verdict(asked.page.review_list, number, "works", change_review.today(), asked.page.production)
    proof.check(f"an answer or a verdict ends the orders of each question on {asked.key}",
                not {asked.question_id, second, third} & set(waiting()), 0)


def content(family: Family) -> dict[str, backup.Entries]:
    saved = {store.name: backup.scan(store) for store in list_stop.read_settings().stores}
    for path in family_move.backup_files(family):
        if path.exists():
            saved[str(path)] = {"": backup.entry(path)}
    if family is Family.CHANGES:
        seen = change_move.seen_path()
        if seen.exists():
            saved[str(seen)] = {"": backup.entry(seen)}
    return saved


def die(family: Family, approved: Path, point: str, target: str = "") -> None:
    """End the process at one write boundary in the sealed copy."""
    def end() -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    if target:
        publish = os.replace

        def interrupt_replace(src: Path, dst: Path) -> None:
            if Path(dst) == Path(target):
                end()
            publish(src, dst)

        with patch.object(os, "replace", interrupt_replace):
            if family_move.move(family, approved) and point == "route-temp":
                _ = family_move.release(family)
        return

    write = list_settings.write_routes

    def after_route(folder: Path, routes: Mapping[Family, Route]) -> None:
        write(folder, routes)
        end()

    if point in ("route", "release"):
        if not family_move.move(family, approved):
            return
        if point == "route":
            with patch.object(list_settings, "write_routes", after_route):
                _ = family_move.release(family)
        else:
            with patch.object(list_stop.ListStop, "release", side_effect=end):
                _ = family_move.release(family)
        return
    if point in ("last", "switch"):
        method = "start_check" if point == "last" else "switch"
        with patch.object(list_stop.ListStop, method, side_effect=end):
            _ = family_move.move(family, approved)
        return

    steps = family_move.FAMILY_MOVES[family]
    pending = steps.pending

    def interrupt(plan: family_move.Plan) -> dict[str, family_move.ItemWrite]:
        writes = pending(plan)
        first = next(iter(writes))
        original = writes[first]

        def save_and_die() -> None:
            original.save()
            end()

        writes[first] = replace(original, save=save_and_die)
        return writes

    with patch.object(steps, "pending", interrupt):
        _ = family_move.move(family, approved)


def fails(family: Family, name: str, path: Path, change: Callable[[], None]) -> bool:
    """Make one fault, check that only the named line fails, and give back the file."""
    before = path.read_bytes()
    change()
    try:
        failed = {line.name for line in family_move.check(family) if not line.passed}
    finally:
        _ = path.write_bytes(before)
    if name not in failed:
        print(f"  the check did not find the fault: {sorted(failed)}")
    return name in failed


def _wrong_destination(plan: family_move.Plan, proof: Proof) -> None:
    def change_destination() -> None:
        moved = plan.moved()[0]
        wrong = moved.copy()
        wrong["item"] = "L2" if moved["item"] == "L1" else "L1"
        family_move.write_plan(replace(plan, records=(wrong, *(row for row in plan.records if row != moved))))

    proof.timed("the check finds an old link to a wrong item",
                lambda: fails(plan.family, "route check", family_move.plan_path(plan.family), change_destination))


def faults(family: Family, proof: Proof) -> None:
    """Test each line of the move check with a fault in the copy."""
    plan = family_move.read_plan(family)
    moved = plan.moved()[0]
    source = Path(moved["path"])
    item = list_records.load(plan.keeper, moved["item"])
    store = list_records.item_store(plan.keeper)
    path = store.path(item.id)
    routes = list_records.folder(plan.keeper) / list_settings.ROUTES_FILE
    steps = family_move.FAMILY_MOVES[family]
    members = staff.snapshot()
    for row in (() if family is Family.CHANGES else plan.moved()):
        current = list_records.load(plan.keeper, row["item"])
        link = steps.inspect(plan, row, current, members, current).link
        if isinstance(link, Path):
            proof.timed("the check finds a missing question number link",
                        lambda path=link: fails(family, "number link check", path, path.unlink))
            break
    else:
        print(f"SKIP missing number link: no registered record in {family}")

    for label, name, file, change in (
            ("a missing old file", "source count", source, source.unlink),
            ("a changed old file", "source count", source, lambda: steps.change_source(moved)),
            ("a missing item", "destination count", path, path.unlink),
            ("a changed history", "history check", path, lambda: steps.change_history(plan.keeper, item.id)),
            ("a wrong route setting", "route check", routes,
             lambda: list_settings.write_routes(routes.parent, {family: Route.SOURCE}))):
        proof.timed(f"the check finds {label}", lambda n=name, f=file, c=change: fails(family, n, f, c))
    if family is not Family.CHANGES:
        _wrong_destination(plan, proof)


def question_place(keeper: staff.StaffId) -> tuple[str, str, tuple[str, ...]]:
    item = list_records.load(keeper, "L2528")
    page = list_page.action_state(keeper, item)
    tabs = tuple(row.tab for row in for_you.read(members=staff.local_snapshot()).open_rows
                 if row.item == ActionListItem(item.number))
    return page.get("reply_chip", ""), page.get("needs_me", ""), tabs


def exchange(server: HTTPServer, path: str, fields: dict[str, str], headers: dict[str, str],
             limit: float) -> tuple[int, str, bytes]:
    """Return the status, the hold header and the body of one request."""
    origin = f"http://{BOX_ADDRESS}:{server.server_port}"
    connection = HTTPConnection(BOX_ADDRESS, server.server_port, timeout=limit)
    try:
        connection.request("POST" if fields else "GET", path, urlencode(fields) if fields else None,
                           {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded", **headers})
        with connection.getresponse() as response:
            return response.status, response.headers.get("X-Send-Hold", ""), response.read()
    finally:
        connection.close()


def held_result(server: HTTPServer, hold: str, *, limit: float = REQUEST_SECONDS) -> tuple[int, bytes]:
    """Read the final reply from the address that the page reads."""
    ends = time.monotonic() + limit
    while (left := ends - time.monotonic()) > 0:
        status, marker, body = exchange(server, f"{send_hold.HOLD_PATH}/{hold}", {}, {}, left)
        if marker != send_hold.HoldHeader.PENDING.value:
            return status, body
        time.sleep(0.1)
    raise RuntimeError(f"The held request {hold} has no reply after {limit:g} seconds.")


def request(server: HTTPServer, path: str, fields: dict[str, str], headers: dict[str, str],
            expected: int = 200) -> dict[str, object]:
    status, marker, body = exchange(server, path, fields, headers, REQUEST_SECONDS)
    if status == 202 and marker != send_hold.HoldHeader.HELD.value:
        raise RuntimeError(f"Proof request to {path} returned 202 without the hold header.")
    if status == 202 and expected != 202:
        # The server keeps a repeat until the first action ends. Read its result as the page does.
        status, body = held_result(server, str(cast(dict[str, object], json.loads(body))["hold"]))
    if status != expected:
        raise RuntimeError(f"Proof request to {path} returned {status}, expected {expected}.")
    return cast(dict[str, object], json.loads(body))


def stop_command(*args: str) -> bool:
    """Only the child holds admission. The parent serves the waiting form."""
    return subprocess.run([sys.executable, "-m", "scripts.production.family_move_proof", *args],
                          cwd=CODE, check=False).returncode == 0


def undo_stop(family: Family, name: str = "Undo proof") -> None:
    plan = family_move.read_plan(family)
    with list_stop.list_stop(name) as stop:
        stop.back_up(family_move.backup_files(family))
        stop.start_change()
        list_settings.write_routes(list_records.folder(plan.keeper), {family: Route.SOURCE})
        stop.start_check()
        stop.switch()


def release_with_hold(family: Family, identity: str, words: str) -> bool:
    keeper = family_move.read_plan(family).keeper
    release = list_stop.ListStop.release

    def checked_release(stop: list_stop.ListStop) -> None:
        item = list_records.load(keeper, identity)
        if any(isinstance(entry.what, list_records.PageFeedback) and words in entry.what.words for entry in item.log):
            raise RuntimeError("The held form changed the item before release.")
        print("PASS the held words are absent after the release check", flush=True)
        release(stop)

    with patch.object(list_stop.ListStop, "release", checked_release):
        if family is Family.INVESTIGATIONS:
            with patch.object(family_move, "inventory_path", return_value=SEALED / "work/replay-inventory.json"):
                return family_move.release(family)
        return family_move.release(family)


def changed_paths(step: str, before: dict[str, backup.Entries], after: dict[str, backup.Entries]) -> None:
    roots = {store.name: store.path for store in list_stop.read_settings().stores}
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name, {}), after.get(name, {})
        for path in sorted(old.keys() | new.keys()):
            if old.get(path) != new.get(path):
                print(step, roots.get(name, Path(name)) / path, flush=True)


ANSWERED_CHANGE = "hana/C414"


def _open_questions(plan: family_move.Plan) -> dict[str, tuple[family_move.PlannedRecord, delivery_state.OpenQuestion]]:
    """Read each question without an answer from the old delivery files."""
    found: dict[str, tuple[family_move.PlannedRecord, delivery_state.OpenQuestion]] = {}
    root = change_routing.review_root()
    for row in plan.moved():
        path = change_routing.delivery_path(root, Path(row["path"]), row["key"].partition("/")[2])
        question = change_routing.delivery_slots(path).question
        if isinstance(question, delivery_state.OpenQuestion):
            found[row["key"] + "/question:" + question.question_id] = row, question
    return found


def _waiting_changes(plan: family_move.Plan) -> dict[str, str]:
    """A change with a verdict is done, so its question does not wait."""
    verdicts = change_move.source_verdicts()
    return {row["item"]: prompt for prompt, (row, _) in _open_questions(plan).items() if not verdicts[row["key"]]}


type Marks = dict[str, tuple[str, str, str]]
type DueOrders = list[tuple[str, str, str]]


def due_orders(keeper: staff.StaffId, moment: datetime) -> DueOrders:
    """Name each question on an open change that has a due order, and who gets it."""
    return sorted((order.question.question_id, order.first, order.second) for order in
                  the_list.due_change_question_orders(list_records.item_store(keeper), staff.snapshot(), moment))


def show_marks(plan: family_move.Plan) -> Marks:
    """Read the Show group, the mark and the note about nate's words of each item with a change."""
    marks: Marks = {}
    names, today = staff_names.StaffNames(staff.snapshot()), the_list.now()
    for identity in sorted({row["item"] for row in plan.moved()} - {"new"}):
        item = list_records.load(plan.keeper, identity)
        # action_state uses item_reply with the same attention flags as the List page.
        state = list_page.action_state(plan.keeper, item)
        pill = list_page.ListChip(state["reply_pill"]) if state["reply_pill"] else None
        marks[identity] = (state["reply_chip"], list_page.shown_state(item, pill),
                           list_page.words_note(list_page.ListRecord(plan.keeper, item), names, today))
    return marks


def answer_card(plan: family_move.Plan) -> str:
    """Read the questions and answers that nate sees when he opens the change on its List item."""
    identity = next(row["item"] for row in plan.moved() if row["key"] == ANSWERED_CHANGE)
    if list_records.load(plan.keeper, identity).state is list_records.ItemState.CLOSED:
        return ""
    card = list_page.linked_change_card(review_link.review_root(), f"{plan.keeper}/{identity}", ANSWERED_CHANGE)
    section = re.search(r"<section [^>]*data-change-exchange>(.*?)</section>", card, re.DOTALL)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", section[1])).split()) if section else ""


def check_marks(plan: family_move.Plan, proof: Proof, before: Marks, card: str) -> None:
    """Compare what nate sees before and after the move."""
    waiting, after = _waiting_changes(plan), show_marks(plan)
    changed = {identity for identity in before if before[identity] != after[identity]}
    for identity in sorted(changed):
        print(f"{identity} Show group and mark {before[identity]} to {after[identity]}", flush=True)
    # The approved exception makes these Tasks Delivered. A waiting question shows its answer mark.
    proof.check(f"{len(before)} items keep their Show group and mark, except {sorted(waiting)} and the planned deliveries",
                before.keys() <= after.keys() and changed <= waiting.keys() | set(plan.delivered)
                and all(before[identity][0] == after[identity][0] for identity in changed - waiting.keys())
                and all(before[identity][2] == after[identity][2] for identity in changed), 0)
    for identity in sorted(waiting):
        item = list_records.load(plan.keeper, identity)
        if item.state is not list_records.ItemState.CLOSED and not the_list.parking_active(item.parked_until, the_list.now()):
            proof.check(f"{identity} shows that its question waits for an answer",
                        after[identity][0] == list_page.ListChip.ANSWERING.value, 0)
    shown = answer_card(plan)
    if shown != card:
        print(f"{ANSWERED_CHANGE} card before: {card}\n{ANSWERED_CHANGE} card after: {shown}", flush=True)
    # After a verdict or a close, equal cards are sufficient.
    identity = next(row["item"] for row in plan.moved() if row["key"] == ANSWERED_CHANGE)
    done = (bool(change_move.source_verdicts()[ANSWERED_CHANGE])
            or list_records.load(plan.keeper, identity).state is list_records.ItemState.CLOSED)
    proof.check(f"nate sees the same answer at the check of {ANSWERED_CHANGE}",
                shown == card and (done or "Answer from" in shown), 0)


def _check_done_questions(plan: family_move.Plan, proof: Proof, items: dict[str, list_records.ListItem]) -> None:
    """A verdict ends a question without an answer. The item keeps the words."""
    verdicts = change_move.source_verdicts()
    for prompt, (row, question) in _open_questions(plan).items():
        if not (verdict := verdicts[row["key"]]):
            continue
        item = items[row["item"]]
        pairs = [pair for pair in item.filed_exchanges if list_exchange.exchange_message_id(pair) == prompt]
        messages = [message for message in item.conversation.messages if message.id == prompt] if item.conversation else []
        kind = "feedback" if isinstance(question, review_items.OpenFeedback) else "question"
        proof.check(f"the {kind} of {row['key']} with the verdict {verdict[:20]!r} keeps its words and does not wait",
                    len(pairs) == 1 and pairs[0].question == question.text
                    and pairs[0].answer is list_exchange.QuestionWithoutAnswer.CLOSED
                    and [message.words for message in messages] == [question.text] and item.conversation is not None
                    and all(message.recipient is None or message.id in item.conversation.cancelled for message in messages), 0)


def _close_change(plan: family_move.Plan, proof: Proof, server: serve.ReviewLinksServer) -> None:
    keeper = plan.keeper
    path = next(Path(row["path"]) for row in plan.moved() if row["key"] == "linus/C2045")
    table = path.read_bytes()
    members = staff.snapshot()
    owner = staff.showrunner_owner("linus", members).id
    production = change_review.production_doc("linus", record=members)
    item = the_list.add(keeper, "Close a change during validation", owner=owner, source="proof", changes={})
    row = item_changes.save(path, item.id, "Show the queue.", {
        "merge": "", "live": change_review.today().isoformat(), "check": "Check the queue.", "image": "",
        "production": owner, "producer": owner, "from_record": True, "listing": path.name,
        "request": secrets.token_hex(16), "entry": 1, "urgency": ""}, False)
    key = row["#"]
    attempt = secrets.token_hex(32)
    change_page.save_change_slots(path, key, {
        "question": {"question_id": secrets.token_hex(12), "text": "Which queue?", "answer": "The build queue."},
        "answered_by": owner, "answered_at": the_list.now().isoformat(),
        "validation": {"state": "sent", "attempt": attempt, "feedback": "Check the queue.", "recipients": [owner]}})
    opened = list_records.load(keeper, item.id)
    details = cast(new_records.ChangeDetails, opened.record_details[key])
    pending = item_changes.pending_validation(details)
    proof.check("the open check has a conversation and no verdict",
                opened.state is not list_records.ItemState.CLOSED and opened.conversation is not None
                and opened.conversation.turn is not list_exchange.ConversationTurn.CLOSED
                and pending is not None and pending.get("attempt") == attempt and verdict_words(opened, key) == ("", ()), 0)
    if not proof.passed:
        return
    prefix, token = list_page.signed_item_request(list_page.ListRecord(keeper, opened), list_page.form_secret(server.root))
    fields = {"keeper": keeper, "id": item.id, "request": prefix, "token": token,
              "action": "remove", "words": "", "until": ""}

    def close() -> bool:
        result = request(server, list_page.PAGE_PATH, fields, {})
        if check := result.get("delivery"):
            _ = server.await_item_delivery(str(check))
        return result.get("state") == "sent"

    sent = close()
    saved = list_records.load(keeper, item.id)
    details = cast(new_records.ChangeDetails, saved.record_details[key])
    validation = details.get("validation", {})
    day = details.get("verdict", {}).get("date")
    proof.check("the List close ends the conversation and completes one check with Works",
                sent and saved.state is list_records.ItemState.CLOSED and saved.conversation is not None
                and saved.conversation.turn is list_exchange.ConversationTurn.CLOSED
                and validation.get("attempt") == validation.get("completed_validation") == attempt
                and validation.get("result") == "works" and bool(day)
                and verdict_words(saved, key) == ("works", ("works",)), 0)
    file = list_records.item_store(keeper).path(item.id)
    before = file.read_bytes()
    proof.check("the same close request leaves the item unchanged", close() and file.read_bytes() == before, 0)
    retry = change_review.save_verdict(path, key, "works", production, validation_id=attempt)
    proof.check("the validation retry returns the saved date without a second write",
                isinstance(retry, change_review.VerdictSaved) and any(f"already has this verdict ({day})" in line
                for line in retry.lines) and file.read_bytes() == before, 0)
    conflict = change_review.save_verdict(path, key, VERDICT, production, validation_id=attempt)
    proof.check("different words conflict with the saved verdict and leave the item and table unchanged",
                isinstance(conflict, change_review.VerdictRefused) and f'has the verdict "works" from {day}' in conflict.reason
                and file.read_bytes() == before and path.read_bytes() == table, 0)


@dataclass(frozen=True)
class OldForm:
    """The revision of one open change on the two pages that nate can have open at the move.

    The proof presses Works on the card and Not works in the Studio. Each press has its receiver field and its recipients.
    """
    item: str
    card: str
    studio: str
    card_receiver: str
    studio_receiver: str
    card_recipients: tuple[staff.StaffId, ...]
    studio_recipients: tuple[staff.StaffId, ...]


type OldForms = dict[str, OldForm]


def _card_revision(change: review_items.ReviewItem, members: staff.StaffSnapshot) -> str:
    assets: dict[str, str] = {}
    review_page.retain_asset(change, assets)
    return review_page.record_revision(change, assets, members)


def _receiver_field(receivers: dict[str, page_frame.SendReceiver], outcome: str) -> str:
    """Return the field that the script of each page adds to its form."""
    return change_browser.receiver_field(change_browser.action_receiver(receivers, outcome, ""))


@item_changes.session
def old_change_forms(plan: family_move.Plan) -> OldForms:
    root, members, zone = review_link.review_root(), staff.snapshot(), user_zone()
    changes = review_page.read_linked_changes(root, {row["key"] for row in plan.moved()}, members, zone=zone)
    forms: OldForms = {}
    for change in review_items.apply_list_handoffs(list(changes.values()), zone, members=members):
        source = change.source
        if change.state is review_items.ReviewState.DONE or not isinstance(source, review_items.ChangeSource):
            continue
        identity = source.row.get(change_review.ITEM, "")
        item = list_records.load(plan.keeper, identity) if identity else None
        target = (review_actions.linked_change_target(plan.keeper, item, change)
                  if item and item.state is not list_records.ItemState.CLOSED else None)
        forms[change.key] = OldForm(
            identity, _card_revision(change, members), review_page.linked_change_revision(change, target) if target else "",
            _receiver_field(review_page.review_receivers(change, members), "works"),
            _receiver_field(review_page.linked_change_receivers(change, members, target), "not works") if target else "",
            review_page.review_action_recipients(change, members).get("works", ()), target.fault_recipients if target else ())
    return forms


@item_changes.session
def check_old_forms(plan: family_move.Plan, proof: Proof, forms: OldForms) -> None:
    root, members = review_link.review_root(), staff.snapshot()
    changes = review_page.read_linked_changes(root, set(forms), members, zone=user_zone())
    faults: list[str] = []
    for key, form in forms.items():
        try:
            with review_page.opened_change(root, changes[key], form.card, members) as shown:
                card = _card_revision(shown, members)
                studio = (review_page.linked_change_revision(shown, review_actions.read_linked_change_target(
                    f"{plan.keeper}/{form.item}", shown)) if form.studio else "")
            if (card, studio) != (form.card, form.studio):
                faults.append(f"{key}: card {card == form.card}, Studio {studio == form.studio}")
        except (review_items.ReviewRecordChanged, LookupError, OSError) as error:
            faults.append(f"{key}: {type(error).__name__} {error}")
    for fault in faults[:40]:
        print(f"  {fault}")
    studio_forms = sum(bool(form.studio) for form in forms.values())
    proof.check(f"the pages from before the move still fit all {len(forms)} open changes, {studio_forms} of them on the Studio",
                bool(studio_forms) and not faults, len(faults))


def _check_old_verdict(plan: family_move.Plan, proof: Proof, server: serve.ReviewLinksServer, key: str, verdict: str,
                       address: str, fields: dict[str, str], headers: dict[str, str], recipients: tuple[staff.StaffId, ...],
                       sends: list[tuple[staff.StaffId, str]]) -> None:
    """One press on an old page gives one verdict on the item and one message to each recipient. A repeat changes nothing."""
    identity = next(row["item"] for row in plan.moved() if row["key"] == key)
    file = list_records.item_store(plan.keeper).path(identity)

    # The first repeat waits for the end of the press.
    _ = request(server, address, fields, headers)
    saved, sent = file.read_bytes(), len(sends)
    item = list_records.load(plan.keeper, identity)
    title = item_changes.cells(item, key)["Change"]
    told = Counter(recipient for recipient, message in sends
                   if f": {verdict}\n" in message and f"\nChange: {title}\n" in message)
    proof.check(f"the verdict of the old page on {key} goes one time to each of its {len(recipients)} recipients",
                bool(recipients) and told == Counter(set(recipients)), 0)
    _ = request(server, address, fields, headers)
    item = list_records.load(plan.keeper, identity)
    proof.check(f"an old page sets one verdict on {key} and a repeat changes nothing",
                verdict_words(item, key) == (verdict, (verdict,)) and file.read_bytes() == saved
                and len(sends) == sent and not any(review_page.card_url(key) in notice.words
                                                        for notice in the_list.feedback_requests(item).values()), 0)


def _pressed_change(plan: family_move.Plan, forms: OldForms, reserved: set[str]) -> str:
    """Choose an open change with a Studio form that no other check uses."""
    for row in plan.moved():
        form = forms.get(row["key"])
        if (form is None or not form.studio or form.item != row["item"] or row["key"] in reserved
                or not form.card_recipients or not form.studio_recipients):
            continue
        if not verdict_words(list_records.load(plan.keeper, row["item"]), row["key"])[0]:
            reserved.add(row["key"])
            return row["key"]
    raise RuntimeError("The plan has no open change for a form from before the move.")


def http_forms(plan: family_move.Plan, proof: Proof, claim: StoppedAnswer, keys: set[str], sent_before: int,
               deliveries: list[str], forms: OldForms | None = None, reserved: set[str] | None = None) -> None:
    """Use the page handlers and the Undo store. Stop delivery only at the staff boundary."""
    root = review_link.review_root()
    changes = plan.family is Family.CHANGES
    reserved, forms = reserved or set(), forms or {}
    chosen = [_pressed_change(plan, forms, reserved) for _ in range(2)] if changes else []
    linked = (next(row for row in plan.moved() if row["key"] == chosen[0]) if changes else
              next(row for row in plan.moved()[1:] if row["group"] == "history"))
    key = linked["key"]
    browser = change_page.ReviewBrowser(*change_browser.browser_manifest(change_page.console_folder(root)))
    token = change_browser.row_token(browser, key)
    sent_after: list[str] = []
    sends: list[tuple[staff.StaffId, str]] = []

    def accept(recipient: staff.StaffId, sender: str, message: str, **options: str) -> change_page.DeliveryConfirmed:
        assert recipient and sender and options
        if options.get("key", "") in keys:
            sent_after.append(options["key"])
        deliveries.append(message)
        sends.append((recipient, message))
        return change_page.DeliveryConfirmed()

    def notices(words: str) -> list[list_records.PageFeedback]:
        item = list_records.load(plan.keeper, linked["item"])
        return [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)
                and words in entry.what.words]

    recovered = Event()
    recover = list_page.recover_pending
    startup_notices: set[str] = set()

    def startup(ledger: Path, *, send_notice: Callable[[list_page.ListFeedbackDelivery], object],
                stopping: Callable[[], bool], held: Callable[[str], bool]) -> None:
        before = content(plan.family)
        def track(notice: list_page.ListFeedbackDelivery) -> object:
            startup_notices.add(notice.identity)
            return send_notice(notice)

        recover(ledger, send_notice=track, stopping=stopping, held=held)
        changed_paths("List startup recovery changed", before, content(plan.family))
        recovered.set()

    with (patch.object(change_page, "send_to_staff", new=accept),
          patch.object(list_page, "recover_pending", startup), page_server() as server):
        button = "not works" if changes else "answer"
        address = list_page.STUDIO_CARD_PATH if changes else review_page.PAGE_PATH
        studio = {"revision": forms[key].studio, "studio_item": f"{plan.keeper}/{linked['item']}",
                  "receiver": forms[key].studio_receiver,
                  "fault_recipients": " ".join(forms[key].studio_recipients)} if changes else {}
        cancelled = send_hold.new_hold_id()
        removed = "Undo the change proof layout."
        if changes:
            headers = {review_page.SAVE_ATTEMPT_HEADER: secrets.token_hex(16),
                       send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: cancelled}
            fields = {"row": key, "token": token, "outcome": button, "feedback": removed, **studio}
            _ = request(server, address, fields, headers, 202)
            held = admission.is_stopped() and server.send_holds.has_hold(cancelled)
            undo = request(server, f"{send_hold.HOLD_PATH}/{cancelled}/undo", {"action": "undo"}, {})
            proof.check("Undo cancels the held change before release", held and undo.get("outcome") == "undone", 0)
        for kind in (("release",) if changes else ("release", "direct", "recover")):
            words = f"Keep the {kind} proof layout."
            fields = {"row": key, "token": token, "outcome": button, "feedback": words, **studio}
            headers = {review_page.SAVE_ATTEMPT_HEADER: secrets.token_hex(16)}
            if kind == "direct":
                result = request(server, review_page.PAGE_PATH, fields, headers)
                repeated = request(server, review_page.PAGE_PATH, fields, headers)
                proof.check("a direct form without an Undo ID repeats its receipt", result == repeated, 0)
            else:
                if kind == "recover":
                    proof.timed("stop for Undo recovery", lambda: stop_command("undo-stop", plan.family))
                    if not proof.passed:
                        return
                hold = send_hold.new_hold_id()
                headers.update({send_hold.HOLD_HEADER: "1", send_hold.REQUEST_HEADER: hold})
                _ = request(server, address, fields, headers, 202)
                proof.check(f"Undo holds the form before {kind}", admission.is_stopped()
                            and server.send_holds.has_hold(hold) and not notices(words), 0)
                if not proof.passed:
                    return
                if kind == "release":
                    proof.check("server startup leaves the stopped answer open", claim.intact(plan.keeper), 0)
                    proof.timed("release", lambda: stop_command("held-release", linked["item"], words, plan.family))
                else:
                    proof.timed("recover while Undo holds the form", lambda: stop_command("recover", plan.family)
                                and list_settings.is_moved(plan.family))
                if not proof.passed:
                    return
                _ = server.send_holds.send_now(hold)
                status, body = held_result(server, hold)
                if status != 200:
                    raise RuntimeError(f"The held {kind} form returned {status}, expected 200.")
                result = cast(dict[str, object], json.loads(body))
                if changes:
                    proof.check("release cannot save or send the cancelled change",
                                not server.send_holds.send_now(cancelled) and not notices(removed)
                                and not any(removed in message for message in deliveries), 0)
                    _check_old_verdict(plan, proof, server, key, f"not works: {words}", address, fields,
                                       {**headers, send_hold.HOLD_HEADER: "0"}, forms[key].studio_recipients, sends)
                    second = chosen[1]
                    card = {"row": second, "token": change_browser.row_token(browser, second), "outcome": "works",
                            "feedback": "", "revision": forms[second].card, "receiver": forms[second].card_receiver}
                    direct = {review_page.SAVE_ATTEMPT_HEADER: secrets.token_hex(16),
                              send_hold.REQUEST_HEADER: send_hold.new_hold_id()}
                    _ = request(server, review_page.PAGE_PATH, card, direct)
                    _check_old_verdict(plan, proof, server, second, "works", review_page.PAGE_PATH, card, direct,
                                       forms[second].card_recipients, sends)
            if not changes:
                saved = notices(words)
                proof.check(f"the {kind} form saves and sends its words once",
                            bool(result.get("studio_url")) and len(saved) == 1 and saved[0].state == "sent"
                            and saved[0].words.count(words) == 1 and sum(words in text for text in deliveries) == 1, 0)
            if kind == "release":
                proof.timed("server startup completes the answer after release",
                            lambda: recovered.wait(120) and not claim.path.exists())
                if plan.family is Family.INVESTIGATIONS:
                    print(f"Old notices at startup | before {sent_before} | after {len(sent_after)}")
                    proof.check("Startup sends the same number of old notices", sent_before == len(sent_after), 0)
                check_released(plan.family, proof)
                if changes and proof.passed:
                    waiting = _waiting_changes(plan)
                    prompts = [message.words for identity, prompt in waiting.items()
                               if (thread := list_records.load(plan.keeper, identity).conversation)
                               for message in thread.messages if message.id == prompt]
                    proof.check("server startup sends no notice for the waiting changes",
                                startup_notices.isdisjoint(waiting) and len(prompts) == len(waiting)
                                and not any(prompt in text for prompt in prompts for text in deliveries), 0)
                    _close_change(plan, proof, server)
            if not proof.passed:
                return


def check_released(family: Family, proof: Proof) -> None:
    released = content(family)
    def unchanged() -> bool:
        ok = stop_command("recover", family)
        after = content(family)
        if after != released:
            changed_paths("Recovery after release changed", released, after)
        return ok and after == released and list_settings.is_moved(family)

    proof.timed("recovery after release cannot restore old data", unchanged)


@contextmanager
def page_server() -> Generator[serve.ReviewLinksServer]:
    with serve.ReviewLinksServer((BOX_ADDRESS, 0), review_link.review_root()) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def question_writes(keeper: staff.StaffId, proof: Proof, server: serve.ReviewLinksServer) -> None:
    action = list_exchange.ConversationAction
    nate = list_exchange.Nate.USER
    item = list_records.load(keeper, "L2528")
    recipient = item.producer if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
    ask = the_list.save_message(keeper, item.id, sender=nate, recipient=recipient, action=action.ASK,
                                request="proof-followup", words="Which layout did you use?")
    assert ask is not None
    reply = the_list.save_message(keeper, item.id, sender=recipient, reply_to=ask.message.id, action=action.REPLY,
                                  request="proof-reply", words="The wide layout.")
    saved = list_records.load(keeper, item.id).conversation
    proof.check("L2528 saves the follow-up and reply", saved is not None and reply is not None
                and saved.messages[-2:] == (ask.message, reply.message), 0)

    studio_answer(keeper, proof, server)


def studio_answer(keeper: staff.StaffId, proof: Proof, server: serve.ReviewLinksServer) -> None:
    members = staff.snapshot()
    path = the_list.allocate_question(keeper, members)
    folder = record_store.default_question_folder(keeper)
    with update_registration.question_numbers() as numbers:
        number = numbers.next_id(folder)
        fields = update_registration.OutstandingItem(since=the_list.now().isoformat(timespec="minutes"), text="Choose a layout",
                                                      question="Use the wide layout?", asked_by=keeper, review_id=number)
        record = update_registration.QuestionRecord(path, keeper, keeper, fields, "open")
        with numbers.write(path, number, keeper, folder=folder, new_record=True):
            answer_sources.create_question(record, members)
    opened = list_records.load(keeper, path.stem)
    conversation = opened.conversation
    assert conversation is not None
    proof.check("a new question waits for nate", conversation.membership() is list_exchange.ConversationMembership.QUESTIONS, 0)
    key = update_registration.staff_question_source_key(record)
    server.review_cache.invalidate()
    card = server.review_cache.get().list_inline_body(server.root, key, f"{keeper}/{opened.id}").decode()
    inputs = re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', card)
    form = {field[1]: html.unescape(field[2]) for field in inputs
            if field[1] in ("row", "token", "revision", "list_copy", "list_item")}
    attempt = secrets.token_hex(16)
    words = "Yes, use the wide layout."
    form.update(outcome="answer", feedback=words)
    headers = {review_page.SAVE_ATTEMPT_HEADER: attempt, review_page.DELIVERY_RESULT_HEADER: "1"}
    first = request(server, review_page.PAGE_PATH, form, headers)
    proof.check("Studio confirms the saved words", first.get("words_saved") is True, 0)
    repeated = request(server, review_page.PAGE_PATH, form, headers)
    proof.check("the repeated Studio form confirms the saved words", repeated.get("words_saved") is True, 0)
    receipt = {"row": form["row"], "token": form["token"], "feedback": words, "failure_attempt": attempt,
               "reason": "Check the receipt after a repeat."}
    result = request(server, review_page.SAVE_FAILURE_PATH, receipt, {})
    proof.check("the Studio receipt confirms the attempt", result.get("outcome") == "saved", 0)
    closed = list_records.load(keeper, opened.id)
    assert closed.conversation is not None
    answer = closed.conversation.replies().get(conversation.first)
    proof.check("the answer belongs to the Studio request", answer is not None and answer.request == "review/" + attempt, 0)
    proof.check("the Studio form saves one answer", answer is not None and answer.words == words
                and sum(message.words == words for message in closed.conversation.messages) == 1, 0)
    registered = update_registration.read_question_record(path)
    proof.check("the answer closes the new question", closed.state is list_records.ItemState.CLOSED
                and registered.status == "closed" and registered.item.get("review_id") == number, 0)


def old_forms(proof: Proof) -> None:
    """Use the old keys from the move. Stop both deliveries at the staff boundary."""
    plan = family_move.read_plan(Family.QUESTIONS)
    linked = plan.moved()[0]
    stored = next(row for row in plan.records if row["item"] == family_move.STORED and not row["open"])
    root = review_link.review_root()
    status = change_page.DeliveryStatus(root)
    cache = review_page.ReviewSnapshotCache(root, start_worker=False)
    sent: list[staff.StaffId] = []
    messages: list[str] = []

    def accept(recipient: staff.StaffId, sender: str, message: str, *, key: str) -> change_page.DeliveryConfirmed:
        assert sender and message and key
        sent.append(recipient)
        messages.append(message)
        return change_page.DeliveryConfirmed()

    def submit(row: family_move.PlannedRecord, request: str) -> str:
        return moved_saves.save(cache, status, row["key"], request, "Answer", "Keep the wide layout.")

    try:
        with patch.object(change_page, "send_to_staff", new=accept):
            url = submit(linked, "proof-linked")
            item = list_records.load(plan.keeper, linked["item"])
            owner = item.producer if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
            notices = [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)
                       and entry.what.request == "proof-linked"]
            proof.check("the old form saves on its item", len(notices) == 1 and notices[0].state == "sent"
                        and "Keep the wide layout." in notices[0].words and sent == [owner]
                        and page_frame.list_item_fragment(plan.keeper, item.number) in url, 0)
            original = update_registration.read_question_record(Path(stored["path"]))
            recipient = original.owner if staff.snapshot().by_id(original.owner) is not None else plan.keeper
            before = {entry.id for entry in the_list.records(plan.keeper)}
            new_url = submit(stored, "proof-stored")
            question, = [entry for entry in the_list.records(plan.keeper) if entry.id not in before]
            expected = f"nate: Answer\n{review_page.card_url(stored['key'])}\nKeep the wide layout."
            proof.check("a closed question without an item makes one Working Question",
                        new_url != url and new_url.startswith(page_frame.STUDIO_PAGE_PATH + "#item=")
                        and page_frame.list_item_fragment(plan.keeper, question.number) in new_url
                        and question.item_type is list_records.ItemType.QUESTION
                        and question.state is list_records.ItemState.WORKING and question.owner == recipient
                        and question.conversation is not None
                        and [entry.words for entry in question.conversation.messages] == [expected]
                        and sent == [owner, recipient] and "Keep the wide layout." in messages[-1], 0)
            proof.check("a second send saves and sends nothing twice",
                        submit(linked, "proof-linked") == url and submit(stored, "proof-stored") == new_url
                        and list_records.load(plan.keeper, item.id) == item and sent == [owner, recipient]
                        and [entry for entry in the_list.records(plan.keeper) if entry.id not in before] == [question], 0)
    finally:
        cache.close()


def investigation_links(plan: family_move.Plan, proof: Proof) -> None:
    """Read the old cards in one batch. Keep one destination index for this read-only pass."""
    members = staff.snapshot()
    numbers: dict[staff.StaffId, set[str]] = {}
    for row in plan.records:
        _, owner, number = row["key"].split("/")
        numbers.setdefault(staff.StaffId(owner), set()).add(number)
    cards = review_items.investigation_items(members, owners=tuple(numbers), states=(review_items.ReviewState.DONE,),
                                             linked_ids=numbers)
    short = full = submissions = expected = 0
    with (patch.object(obsolete_records, "old_records", new=cache(obsolete_records.old_records)),
          patch.object(family_move, "read_plan", new=cache(family_move.read_plan))):
        for row in plan.moved():
            key = row["key"]
            source = investigation.move_source(Path(row["path"]))
            name = f"{members.page_name(source.owner)}/{source.id}"
            card = review_page.legacy_item(cards, name, "investigation")
            aliases = [key]
            if card is not None and card.key == key:
                aliases.append(card.key)
            if source.submission_scope:
                expected += 1
                aliases.append(source.submission_scope)
            for index, alias in enumerate(aliases):
                target = moved_saves.destination(alias)
                if (not isinstance(target, list_records.ScannedListRow) or target.keeper != plan.keeper
                        or target.item.id != row["item"] or key not in target.item.record_details):
                    print(f"Wrong destination for {alias}. Expected {row['item']}.")
                elif alias == source.submission_scope:
                    submissions += 1
                elif index == 0:
                    full += 1
                else:
                    short += 1
            if card is None or card.key != key:
                print(f"Cannot open {name} as {key}.")
    total = len(plan.moved())
    proof.check(f"{short} of {total} short names open the item", short == total, 0)
    proof.check(f"{full} of {total} full keys open the item", full == total, 0)
    proof.check(f"{submissions} of {expected} submission links open the item", submissions == expected, 0)
    proof.check("the old investigation cards read as closed", {card.key for card in cards} >= {
        row["key"] for row in plan.records}, 0)


def studio_form(keeper: staff.StaffId, item: list_records.ListItem, action: str, words: str) -> dict[str, str]:
    root = review_link.review_root()
    attempt, token = list_page.signed_item_request(list_page.ListRecord(keeper, item), list_page.form_secret(root))
    return dict(keeper=keeper, id=item.id, request=attempt, token=token, action=action, words=words, until="")


def submit_studio(fields: dict[str, str], *, send: bool = True) -> None:
    delivery, _ = list_page.save_action(review_link.review_root(), urlencode(fields))
    if send:
        list_page.deliver(delivery)


def receipt(fields: dict[str, str]) -> send_hold.Receipt:
    return save_receipts.check(studio_page.PAGE_PATH, {}, urlencode(fields).encode(), fields["request"][:32])


@dataclass(frozen=True)
class InvestigationRequests:
    complete: dict[str, str]
    result: send_hold.Done
    partial: dict[str, str]

    @classmethod
    def before_move(cls, keeper: staff.StaffId, identity: str) -> InvestigationRequests:
        complete = studio_form(keeper, list_records.load(keeper, identity), "tell", "Keep the first proof message.")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            submit_studio(complete)
        result = receipt(complete)
        if not isinstance(result, send_hold.Done) or sent.call_count != 1:
            raise ValueError(f"{identity} did not finish the first request.")
        return cls(complete, result, {}).next_partial(keeper, identity)

    def next_partial(self, keeper: staff.StaffId, identity: str) -> InvestigationRequests:
        partial = studio_form(keeper, list_records.load(keeper, identity), "tell", "Send the missing proof message.")
        submit_studio(partial, send=False)
        if not isinstance(receipt(partial), send_hold.Partly):
            raise ValueError(f"{identity} did not keep the pending request.")
        return replace(self, partial=partial)

    def replay(self, proof: Proof, step: str) -> None:
        deliveries: list[str] = []

        def accept(recipient: staff.StaffId, sender: str, message: str, **options: str) -> change_page.DeliveryConfirmed:
            assert recipient and sender and options
            deliveries.append(message)
            return change_page.DeliveryConfirmed()

        with patch.object(change_page, "send_to_staff", new=accept):
            before = receipt(self.complete)
            submit_studio(self.complete)
            proof.check(f"{step} keeps the complete attempt and result without a send",
                        before == self.result == receipt(self.complete) and not deliveries, 0)
            pending = receipt(self.partial)
            submit_studio(self.partial)
            submit_studio(self.partial)
            proof.check(f"{step} sends only the missing message once", isinstance(pending, send_hold.Partly)
                        and isinstance(receipt(self.partial), send_hold.Done)
                        and len(deliveries) == 1 and self.partial["words"] in deliveries[0], 0)


def start_workflows(plan: family_move.Plan, proof: Proof) -> None:
    """Use the signed Work on now form on one assigned item of each workflow."""
    remaining = {list_workflows.Workflow.STUDY, list_workflows.Workflow.CODE}
    for row in plan.moved():
        item = list_records.load(plan.keeper, row["item"])
        kind = list_records.item_type(item)
        if not isinstance(kind, list_records.ItemType):
            continue
        workflow = list_workflows.workflow(kind)
        if (workflow not in remaining or isinstance(item.owner, list_records.UnassignedOwner)
                or item.state not in (list_records.ItemState.NEW, list_records.ItemState.QUEUED)):
            continue
        fields = studio_form(plan.keeper, item, "work-on-now", "")
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
            submit_studio(fields)
        started = list_records.load(plan.keeper, item.id)
        proof.check(f"Studio starts {workflow} on {item.id}", started.state is list_records.ItemState.WORKING
                    and started.record_details == item.record_details and sent.call_count == 1
                    and isinstance(receipt(fields), send_hold.Done), 0)
        remaining.remove(workflow)
        if not remaining:
            return
    for workflow in remaining:
        proof.check(f"no assigned New or Queued {workflow} item", False, 0)


def for_you_count() -> int:
    payload = console.for_you_payload(delivery_status=change_page.DeliveryStatus(review_link.review_root()))
    if payload["available"] is not True:
        raise ValueError("The For you count is not available.")
    return payload["count"]


@dataclass(frozen=True)
class NateView:
    """Read the same queues, cards and counts as the console."""
    next_answers: dict[str, str]
    status_line: dict[str, str]
    review_page: frozenset[str]
    for_you: int
    hidden_keys: frozenset[str]
    queues: dict[str, tuple[str, ...]]
    visible: frozenset[str]
    unread: frozenset[tuple[str, list_records.UnreadAnswerId]]
    attention: frozenset[str]

    @property
    def hidden(self) -> int:
        return len(self.hidden_keys)

    @classmethod
    def read(cls, family: Family) -> NateView:
        assert family is Family.INVESTIGATIONS
        kinds = review_items.INVESTIGATION_TYPES
        members = staff.snapshot()
        queues: dict[str, tuple[str, ...]] = {}
        answers: dict[str, str] = {}
        identities = update_registration.QuestionStaff.for_record(members)
        status: dict[str, str] = {row.id: counts_row.row(Path(row.id), [], identities=identities)[0]
                  for row in staff.active(members, "producer")}
        for row in staff.active(members, "showrunner"):
            doc = record_store.local_document(row)
            if doc is None or not doc.is_file():
                continue
            status[row.id] = counts_row.row(Path("showrunner-" + row.id), [], identities=identities)[0]
            started = time.perf_counter()
            queue = next_item.read_queue(next_item.INVESTIGATION, doc, record=members)
            elapsed = time.perf_counter() - started
            if queue.entries:
                print(f"/next time | {row.name} | {len(queue.entries)} entries | {elapsed:.4f} s")
            entries = urgency.queue_order(queue.entries, queue.name)
            queues[row.name] = tuple(entry.key for entry in entries)
            answers[row.name] = entries[0].key if entries else "none"
        root = review_link.review_root()
        cards = review_items.read(root, members=members, kinds=kinds, show="active")
        items = list_records.scan_list_records(require_root=True)
        now = the_list.now()
        attention = frozenset(row.item.id for row in items if the_list.needs_nate(
            row.item, members, parked=the_list.parking_active(row.item.parked_until, now),
            asked_after_park=the_list.asked_after_park(row.item)))
        unread = frozenset((entry.item.id, answer) for entry in items for answer in list_records.unread_answer_ids(entry.item))
        unread = unread.union((card.key, "Review") for card in cards if card.unread_answer and not review_items.on_list(card))
        return cls(answers, status, frozenset(item.key for item in review_items.read_open(root) if item.type in kinds),
                   for_you_count(), frozenset(item.key for item in cards if review_items.on_list(item)), queues,
                   frozenset(item.key for item in cards if not review_items.on_list(item)), unread, attention)

    def show(self, step: str) -> None:
        print(f"NATE SEES | {step} | /next {dict(Counter(self.next_answers.values()))}"
              + f" | status line {sum(bool(text) for text in self.status_line.values())} | Review page {len(self.review_page)}"
              + f" | For you {self.for_you} | hidden {self.hidden} | visible {len(self.visible)}"
              + f" | unread answers {len(self.unread)}")

    def expected_release(self, plan: family_move.Plan) -> NateView:
        """Apply the old bug rule to the source view before any item changes."""
        bugs: set[str] = set()
        states: Counter[investigation.InvestigationState] = Counter()
        hidden = set(self.hidden_keys)
        for row in plan.records:
            key = row["key"]
            record = investigation.move_source(Path(row["path"]))
            if (record.kind is investigation.InvestigationKind.BUG
                    and record.list_destination is investigation.NoListDestination.ABSENT):
                bugs.add(key)
                states[record.state] += 1
                if key in self.visible:
                    hidden.add(key)
            if key not in hidden:
                continue
            # Only active item records supply hidden Review cards. An old staff filing needs a user request.
            item = list_records.load(plan.keeper, row["item"])
            staff_filing = (record.state is investigation.InvestigationState.OPEN and not record.submission_scope
                            and not any(event.who == "nate" and event.words.startswith("question:") for event in record.log))
            if item.state is list_records.ItemState.CLOSED or staff_filing:
                hidden.remove(key)
        state = investigation.InvestigationState
        print(f"Old bugs without a destination | open {states[state.OPEN]} | answer ready {states[state.ANSWER_READY]}"
              + f" | read {states[state.READ]}")
        return replace(self, hidden_keys=frozenset(hidden), visible=self.visible - bugs,
                       review_page=self.review_page - bugs)

    def answer_chips(self, plan: family_move.Plan) -> dict[str, str]:
        chips: dict[str, str] = {}
        for row in plan.moved():
            if (row["key"], "Review") in self.unread:
                item = list_records.load(plan.keeper, row["item"])
                chips[row["key"]] = list_page.action_state(plan.keeper, item)["reply_chip"]
        return chips

    def compare(self, after: NateView, proof: Proof, plan: family_move.Plan, before: NateView,
                chips: dict[str, str]) -> None:
        """Compare the expected release with each actual production and card."""
        moved = "The List items replace the old bug cards."
        for view, old, new, cause in (
            ("/next", sum(key != "none" for key in before.next_answers.values()),
             sum(key != "none" for key in after.next_answers.values()), moved),
            ("status line", sum(bool(text) for text in before.status_line.values()),
             sum(bool(text) for text in after.status_line.values()), "The displayed review counts changed."),
            ("Review page", len(before.review_page), len(after.review_page), moved),
            ("Visible", len(before.visible), len(after.visible), moved),
            ("Hidden", before.hidden, after.hidden, "Active reports on items replace old cards. Closed items leave the view."),
            ("For you", before.for_you, after.for_you,
             f"Items that changed attention state {sorted(before.attention ^ after.attention)}"),
            ("Unread", len(before.unread), len(after.unread), "The item replies differ from the Review answers."),
        ):
            if old != new:
                print(f"{view} | {old} to {new} | {cause}")
        for name in sorted(self.queues.keys() | after.queues.keys()):
            if (self.next_answers.get(name) != after.next_answers.get(name)
                    or self.queues.get(name) != after.queues.get(name)):
                print(f"{name} | expected {self.queues.get(name)} | actual {after.queues.get(name)}")
        for identity in sorted(self.status_line.keys() | after.status_line.keys()):
            if self.status_line.get(identity) != after.status_line.get(identity):
                print(f"{identity} | status {self.status_line.get(identity)} to {after.status_line.get(identity)}")
        proof.check("/next gives the expected answer in each production", self.next_answers == after.next_answers, 0)
        proof.check("The status line gives the expected counts", self.status_line == after.status_line, 0)
        proof.check("Each production keeps its queue keys in order", self.queues == after.queues, 0)
        for label, expected_keys, actual_keys in (("Review", self.review_page, after.review_page),
                                        ("Visible", self.visible, after.visible),
                                        ("Hidden", self.hidden_keys, after.hidden_keys)):
            if expected_keys != actual_keys:
                print(f"{label} | missing {sorted(expected_keys - actual_keys)} | extra {sorted(actual_keys - expected_keys)}")
            proof.check(f"{label} cards match the source records", expected_keys == actual_keys, 0)
        # A returned answer alone does not add an item to Needs me.
        proof.check("For you keeps the same count and items that need attention",
                    self.for_you == after.for_you and self.attention == after.attention, 0)
        older = frozenset(entry for entry in before.unread if not entry[0].startswith("investigation/"))
        added = after.unread - older
        expected: Counter[tuple[str, str]] = Counter()
        for row in plan.moved():
            key = row["key"]
            if key not in chips:
                continue
            source = investigation.move_source(Path(row["path"]))
            submission = source.submission
            origin = (f"submission/{source.kind}/{submission.request_id}"
                      if isinstance(submission, new_item_dialog.ReviewSubmission) else key)
            item = list_records.load(plan.keeper, row["item"])
            expected[item.id, origin] += 1
            chip = list_page.action_state(plan.keeper, item)["reply_chip"]
            print(f"UNREAD | {key} | {item.id} | {item.state} | {chips[key]} to {chip}")
            if not any(identity == item.id and isinstance(reply, list_records.ReturnedAnswerId)
                       and reply.source_key == origin for identity, reply in added):
                print(f"Missing unread answer | {key} | {item.id}")
        actual = Counter((identity, reply.source_key) for identity, reply in added
                         if isinstance(reply, list_records.ReturnedAnswerId))
        if older - after.unread or actual != expected:
            print(f"Unread | lost {sorted(identity for identity, _ in older - after.unread)}"
                  + f" | extra {sorted(identity for identity, _ in (actual - expected).elements())}")
        proof.check("Every earlier item answer stays unread", older <= after.unread, 0)
        proof.check("Each unread Review answer moves to its own item", actual == expected
                    and len(added) == expected.total() and len(before.unread) == len(after.unread), 0)


def notice_keys(plan: family_move.Plan) -> set[str]:
    """Match both the original delivery and the notice on the item."""
    status = change_page.DeliveryStatus(review_link.review_root())
    keys: set[str] = set()
    held: list[str] = []
    for row in plan.records:
        source = Path(row["path"])
        record = investigation.move_source(source)
        if not isinstance(record.submission, new_item_dialog.ReviewSubmission):
            continue
        request = record.submission.request_id
        identity = row["item"]
        if identity != family_move.STORED:
            target = list_records.folder(plan.keeper) / f"{identity}.md"
            keys.add(change_page.review_delivery_key(target, identity, request))
        for name in (request, request + change_page.ASSIGNEE_ROW_SUFFIX):
            page = change_page.ReviewPage(source, source.parent, (name,), "")
            intent = status.slots(page, name).verdict
            if not isinstance(intent, change_page.DeliveryIntent):
                continue
            key = change_page.review_delivery_key(source, name, intent.attempt)
            keys.add(key)
            dispatch = status.closeout_fields(page, name).get("review_dispatch")
            if (dispatch and dispatch.get("held") and dispatch["attempt"] == intent.attempt
                    and dispatch["state"] == "finished" and dispatch.get("keyed") and not record.answered
                    and not all(staff.delivery_recorded(owner, key) for owner in intent.recipients)):
                held.append(record.id)
    print(f"Held notices {len(held)} | {sorted(held)}", flush=True)
    return keys


def source_notices(keys: set[str]) -> int:
    """Finish startup before the proof creates its interrupted requests."""
    recovered = Event()
    sends: list[str] = []
    recover = list_page.recover_pending

    def startup(ledger: Path, *, send_notice: Callable[[list_page.ListFeedbackDelivery], object],
                stopping: Callable[[], bool], held: Callable[[str], bool]) -> None:
        recover(ledger, send_notice=send_notice, stopping=stopping, held=held)
        recovered.set()

    def accept(*args: str, **options: str) -> change_page.DeliveryConfirmed:
        assert args
        if (key := options.get("key", "")) in keys:
            sends.append(key)
        return change_page.DeliveryConfirmed()

    with (patch.object(change_page, "send_to_staff", new=accept),
          patch.object(list_page, "recover_pending", startup), page_server()):
        if not recovered.wait(120):
            raise RuntimeError("The server did not finish recovery.")
    return len(sends)


def investigation_answer(plan: family_move.Plan, proof: Proof) -> None:
    """Answer one open report through the staff command."""
    before = for_you_count()
    members = staff.local_snapshot()
    for row in plan.moved():
        if not row["open"]:
            continue
        source = investigation.move_source(Path(row["path"]))
        if source.submission_scope or source.state is not investigation.InvestigationState.OPEN:
            continue
        owner = members.by_id(source.owner)
        if owner is None or not owner.current_session:
            continue
        item = list_records.load(plan.keeper, row["item"])
        if (item.state is list_records.ItemState.CLOSED or list_records.unread_answer_ids(item)
                or list_page.action_state(plan.keeper, item).get("needs_me") != "false"):
            continue
        words = "The investigation is complete."
        result = subprocess.run([str(CODE / "scripts/lib/py"), str(CODE / "scripts/production/investigation.py"),
                                 "answer", "--id", source.id, "--text", words], capture_output=True, check=False,
                                env={**os.environ, "CLAUDE_CODE_SESSION_ID": owner.current_session})
        saved = list_records.load(plan.keeper, item.id)
        added = [entry for entry in saved.filed_exchanges if entry not in item.filed_exchanges]
        page = list_page.action_state(plan.keeper, saved)
        after = for_you_count()
        proof.check(f"{source.id} adds one answer to {item.id}", result.returncode == 0 and len(added) == 1
                    and len(saved.filed_exchanges) == len(item.filed_exchanges) + 1
                    and isinstance(added[0].answer, list_exchange.ExchangeAnswer)
                    and added[0].answer.text == words, 0)
        proof.check(f"{item.id} has an unread answer", page.get("unread_answer") == "true", 0)
        proof.check(f"{item.id} shows Answered", page.get("reply_chip") == the_list.ListChip.ANSWERED, 0)
        proof.check(f"The unread answer on {item.id} keeps the For you count at {before} (actual {after})",
                    after == before, 0)
        return
    proof.check("The copy has an open report for the staff command", False, 0)


def read_investigations(plan: family_move.Plan, proof: Proof) -> None:
    """Read the earlier of two replies by command and a single reply on the page."""
    members = staff.snapshot()
    caller = next(row for row in members.rows if row.current_session)
    view = NateView.read(plan.family)
    queued = {key for entries in view.queues.values() for key in entries}
    answers = investigation.moved_answers({row.id for row in members.rows})
    candidates = [answer for answer in answers if investigation.investigation_record_key(answer.record) in queued]
    first = ""
    for command in (True, False):
        for answer in candidates:
            record = answer.record
            key = investigation.investigation_record_key(record)
            item = list_records.load(plan.keeper, f"L{answer.destination.number}")
            times = list_records.unread_reply_times(item)
            if len(answer.replies) != 1 or not answer.replies.issubset(times):
                continue
            reply = next(iter(answer.replies))
            if command:
                if len(times) < 2 or not all(time > times[reply] for other, time in times.items() if other != reply):
                    continue
                first = item.id
            elif len(times) != 1 or item.id == first or item.state is not list_records.ItemState.QUEUED:
                continue
            before = family_move.inventory(plan)
            if command:
                result = subprocess.run([str(CODE / "scripts/lib/py"), str(CODE / "scripts/production/investigation.py"),
                                         "read", "--owner", record.owner, "--id", record.id], check=False,
                                        env={**os.environ, "CODEX_THREAD_ID": caller.current_session})
                proof.check(f"The read command accepts {key}", result.returncode == 0, 0)
            else:
                root = review_link.review_root()
                data = list_page.UnreadItemReplies(times).read_data()
                request_id, token = list_page.signed_item_request(list_page.ListRecord(plan.keeper, item),
                                                                  list_page.form_secret(root), change_read=data)
                submit_studio(dict(keeper=plan.keeper, id=item.id, request=request_id, token=token,
                                   action="read", words="", until="", change_read=data))
            after = family_move.inventory(plan)
            saved = list_records.load(plan.keeper, item.id)
            changed = NateView.read(plan.family)
            remaining = {entry for entries in changed.queues.values() for entry in entries}
            proof.check(f"Only {key} leaves /next", remaining == queued - {key}, 0)
            proof.check(f"Only the selected reply on {item.id} becomes read",
                        changed.unread == view.unread - {(item.id, reply)}
                        and list_records.unread_answer_ids(saved) == frozenset(times) - {reply}, 0)
            proof.check(f"{item.id} keeps its state, owner, place and closed time",
                        all(before[item.id].get(field) == after[item.id].get(field)
                            for field in ("state", "owner", "$place", "closed", "producer", "priority")), 0)
            expected = with_changes(before, {item.id: before[item.id]}, {item.id: after[item.id]})
            proof.check(f"The read changes only {item.id} in the List", expected == after, 0)
            queued, view = remaining, changed
            break
        else:
            proof.check("The copy has an answer for the command" if command else "The copy has a page answer", False, 0)
            return


def investigation_place(plan: family_move.Plan) -> tuple[str, ...]:
    """Compare the same open item and its Studio display on both routes."""
    receiving = {row["item"] for row in plan.moved() if row.get("unread")}
    for row in plan.moved():
        if row["open"] and row["item"] not in receiving:
            item = list_records.load(plan.keeper, row["item"])
            if item.state is list_records.ItemState.QUEUED and not isinstance(item.owner, list_records.UnassignedOwner):
                page = list_page.action_state(plan.keeper, item)
                position = family_move.inventory(plan)[item.id]["$place"]
                return item.id, str(item.owner), item.state.value, position, page.get("reply_chip", ""), page.get("needs_me", "")
    raise ValueError("The sealed copy has no queued investigation.")


def open_approved_decisions() -> tuple[tuple[str, ...], ...]:
    """The approved style decisions that give tickets, by owner and creation date, from the store that is in use."""
    folder = Path.home() / "rust/hanadocs/issues"
    return tuple((member.id, *decision) for member in staff.snapshot().rows if member.kind in ("showrunner", "producer")
                 for decision in sorted(
                     (issue.value("date_created"), issue.path.name, issue.value("style_rule"), issue.value("style_crate"),
                      issue.value("style_rule_blob"), issue.value("unit"))
                     for issue in proposal_issue.proposal_store_issues(folder, owner=member.id)
                     if issue.value("status") == "open" and style_proposals.is_decision(issue)
                     and isinstance(proposal_issue.decision_answer(issue), proposal_issue.ApprovedDecision)))


@dataclass(frozen=True)
class MovedQueueView:
    """What nate sees of a family: the /next answers, the status line, the Review page and the For you count."""
    next_answers: dict[str, str]
    status_line: dict[str, int]
    review_page: frozenset[str]
    for_you: int
    hidden: int
    visible: frozenset[str]

    @classmethod
    def read(cls, family: Family) -> MovedQueueView:
        kind = review_items.ReviewType.PROPOSAL if family is Family.PROPOSALS else review_items.ReviewType.EFFICIENCY
        count = review_items.proposals if family is Family.PROPOSALS else review_items.efficiency
        members = staff.snapshot()
        answers: dict[str, str] = {}
        status: dict[str, int] = {}
        for row in staff.active(members, "showrunner"):
            doc = record_store.local_document(row)
            if doc is None or not doc.is_file():
                continue
            # The command also pins the item that it shows. This read leaves the pins as they are.
            entries = next_item.read_queue(kind, doc, record=members).entries
            answers[row.name] = entries[0].item if entries else f"no {kind} is waiting for you"
            status[row.name] = count(doc, record=members)
        root = review_link.review_root()
        cards = review_items.read(root, members=members, kinds=(kind,), show="active")
        payload = console.for_you_payload(delivery_status=change_page.DeliveryStatus(root))
        if payload["available"] is not True:
            raise ValueError("The For you count is not available.")
        return cls(answers, status, frozenset(item.key for item in review_items.read_open(root) if item.type is kind),
                   payload["count"], sum(review_items.on_list(item) for item in cards),
                   frozenset(item.key for item in cards if not review_items.on_list(item)))

    def show(self, step: str) -> None:
        print(f"NATE SEES | {step} | /next {dict(Counter(self.next_answers.values()))}"
              + f" | status line {sum(self.status_line.values())} | Review page {len(self.review_page)}"
              + f" | For you {self.for_you} | hidden cards on the List {self.hidden} | active cards on Review {sorted(self.visible)}")


def _seen() -> frozenset[str]:
    path = change_move.seen_path()
    if not path.exists():
        return frozenset()
    scopes = cast(dict[str, list[str]], json.loads(path.read_bytes()))
    return frozenset(scopes.get(list_page.DELIVERED_NEWS_SCOPE, ()))


def _outbox() -> bytes:
    return OUTBOX.read_bytes() if OUTBOX.exists() else b""


def original_verdicts(plan: family_move.Plan, inventory: family_move.Inventory,
                      cells: dict[str, str]) -> dict[str, str]:
    verdicts = dict(cells)
    for row in plan.moved():
        key = row["key"]
        if not verdicts[key]:
            details = new_records.decode(inventory[row["item"]].get("record_details", ""))
            verdict = cast(dict[str, str], details.get(key, {}).get("verdict", {}))
            verdicts[key] = verdict.get("words", "")
    return verdicts


def _restored_changes(plan: family_move.Plan) -> bool:
    known = obsolete_records.old_records()
    holders = change_move.link_holders(known.rows.values())
    for row in plan.records:
        key = row["key"]
        target = known.targets.get(key)
        if target:
            if target.keeper != plan.keeper or target.item.id != row["item"] or holders.get(key, row["item"]) != row["item"]:
                return False
        elif row["item"] != family_move.STORED or key not in known.sources or not known.sources[key].stored:
            return False
    return True


@list_records.held_list_items()
def _change_forms(plan: family_move.Plan, proof: Proof) -> None:
    status = change_page.DeliveryStatus(review_link.review_root())
    destinations = {row["key"]: row["item"] for row in plan.moved()}

    def submit(key: str, identity: str, words: str) -> str:
        target = moved_saves.destination(key)
        opened = (moved_saves.is_moved(key) and isinstance(target, list_records.ScannedListRow)
                  and target.keeper == plan.keeper and target.item.id == identity)
        proof.check(f"{key} opens {identity}", opened, 0)
        if not opened:
            return ""
        request = send_hold.new_hold_id()
        sent: list[str] = []
        url = moved_saves.save_message(status, key, request, "Feedback", words,
                                       deliver=lambda notice: sent.append(notice.identity))
        item = list_records.load(plan.keeper, identity)
        notice = the_list.feedback_requests(item).get(request)
        proof.check(f"the old form for {key} saves on {identity}",
                    sent == [identity] and notice is not None and words in notice.words
                    and review_page.card_url(key) in notice.words
                    and page_frame.list_item_fragment(plan.keeper, item.number) in url, 0)
        return request

    for key in ("hana/A1", "hana/D1"):
        _ = submit(key, destinations[key], f"Check the original form for {key}.")
    if not proof.passed:
        return
    _stored_change(plan, proof, status)
    _repeat_change(plan, proof, status, "hana/A1", destinations["hana/A1"])
    # Choose a real reply with both messages in the conversation.
    for row in plan.moved():
        key = row["key"]
        previous = row["item"]
        source = list_records.load(plan.keeper, previous)
        if not source.conversation or previous == "L1651" or previous == "L5698":
            continue
        pairs = tuple(pair for pair in source.filed_exchanges if pair.source_key == key)
        prompts = {list_exchange.exchange_message_id(pair) for pair in pairs
                   if isinstance(pair.answer, list_exchange.ExchangeAnswer)}
        messages = tuple(m for m in source.conversation.messages if m.id.startswith(key + "/")
                         or m.reply_to.startswith(key + "/"))
        if any(m.reply_to in prompts for m in messages):
            break
    else:
        proof.check("a change has a reply to transfer", False, 0)
        return
    target = the_list.add(plan.keeper, "Check a transferred change", owner=plan.keeper, source="proof", changes={})
    item_changes.transfer(Path(row["path"]), key.partition("/")[2], target.id, expected=previous)
    former = list_records.load(plan.keeper, previous)
    current = list_records.load(plan.keeper, target.id)

    def reports(item: list_records.ListItem) -> tuple[list_records.ListReport, ...]:
        return tuple(r for r in list_records.item_reports(item) if r.evidence_key == key
                     and r.kind in (list_records.ReportKind.CHANGE, list_records.ReportKind.VALIDATION))

    moved_ids = {message.id for message in messages}
    proof.check(f"only {target.id} holds the reports, Details and replies of {key}",
                key in current.reviews and key not in former.reviews and not reports(former)
                and reports(current) == reports(source) and key not in former.record_details
                and current.record_details.get(key) == source.record_details[key]
                and not any(pair.source_key == key for pair in former.filed_exchanges)
                and current.filed_exchanges == pairs and current.conversation is not None
                and current.conversation.messages == messages and (former.conversation is None
                or not any(m.id in moved_ids for m in former.conversation.messages)), 0)
    words = "Check the form after the transfer."
    request = submit(key, target.id, words)
    old = the_list.feedback_requests(list_records.load(plan.keeper, previous))
    proof.check("the previous holder receives no words after the transfer",
                bool(request) and request not in old and all(words not in entry.words for entry in old.values()), 0)


def _released_history(plan: family_move.Plan, proof: Proof) -> None:
    lines = family_move.check(Family.CHANGES)
    for line in lines:
        for fault in line.faults:
            print(f"  {fault}")
    proof.check("the change history survives later work", all(line.passed for line in lines), 0)
    if not proof.passed:
        return
    store = list_records.item_store(plan.keeper)
    for row in plan.moved():
        key = row["key"]
        events = change_move.source_events(key, Path(row["path"]))
        if not events:
            continue
        path = store.path(row["item"])
        data = path.read_bytes()
        line_bytes = the_list.moved_log_lines((change_move.event(key, events[0]),)).encode() + b"\n"
        if line_bytes not in data.splitlines(keepends=True):
            continue
        try:
            _ = path.write_bytes(data.replace(line_bytes, b"", 1))
            faults = [fault for line in family_move.check(Family.CHANGES) if line.name == "history check"
                      for fault in line.faults]
            proof.check(f"the check finds the missing event for {key}",
                        any(fault.startswith(f"{key}:") and "event" in fault for fault in faults), 0)
        finally:
            _ = path.write_bytes(data)
        return
    proof.check("a moved change has an old event to remove", False, 0)


@contextmanager
def _stored_row(plan: family_move.Plan) -> Generator[str]:
    """Give one change with no item. Add a withdrawn row to a table when the List has no such change."""
    stored = next((row["key"] for row in plan.records if row["item"] == family_move.STORED), "")
    if stored:
        yield stored
        return
    header = "| # | Change | Verdict |"
    path = next(path for path in map(Path, dict.fromkeys(row["path"] for row in plan.records))
                if header in path.read_text())
    original = path.read_bytes()
    lines = original.decode().split("\n")
    start = next(index for index, line in enumerate(lines) if line.startswith(header))
    columns = [cell.strip() for cell in lines[start].strip().strip("|").split("|")]
    values = {"#": "C999999", "Change": "A stored change for the proof", "Verdict": change_review.WITHDRAWN, "Date": "2026-12-21"}
    lines.insert(start + 2, "| " + " | ".join(values.get(column, "") for column in columns) + " |")
    known = {key for key, _, _ in change_move.records()}
    try:
        _ = path.write_text("\n".join(lines))
        key, = {key for key, _, _ in change_move.records()} - known
        yield key
    finally:
        _ = path.write_bytes(original)


def _stored_change(plan: family_move.Plan, proof: Proof, status: change_page.DeliveryStatus) -> None:
    with _stored_row(plan) as key:
        _send_stored(plan, proof, status, key)


def _send_stored(plan: family_move.Plan, proof: Proof, status: change_page.DeliveryStatus, key: str) -> None:
    before = {item.id for item in the_list.records(plan.keeper, include_closed=True)}
    identity = send_hold.new_hold_id()
    words = "Check the archived change."
    members = staff.snapshot()
    recipient = members.by_id(moved_saves.record_owner(status.root, key, members))
    owner = recipient.id if recipient else plan.keeper
    with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()) as sent:
        url = moved_saves.save_message(status, key, identity, "Feedback", words)
        repeated = moved_saves.save_message(status, key, identity, "Feedback", words)
    added = [item for item in the_list.records(plan.keeper, include_closed=True) if item.id not in before]
    proof.check(f"the stored form for {key} files one Question and sends it once",
                moved_saves.destination(key) is moved_saves.StoredRecord.WITHOUT_ITEM and len(added) == 1
                and list_records.item_type(added[0]) is list_records.ItemType.QUESTION
                and added[0].owner == owner and sent.call_count == 1 and sent.call_args.args[0] == owner
                and page_frame.list_item_fragment(plan.keeper, added[0].number) in url and repeated == url
                and added[0].conversation is not None and [m.words for m in added[0].conversation.messages]
                == [f"nate: Feedback\n{review_page.card_url(key)}\n{words}"], 0)


def _repeat_change(plan: family_move.Plan, proof: Proof, status: change_page.DeliveryStatus,
                   key: str, identity: str) -> None:
    words = "Keep the same proof colors."
    first, second = send_hold.new_hold_id(), send_hold.new_hold_id()

    def save(request_id: str) -> list_records.ListItem:
        _ = moved_saves.save_message(status, key, request_id, "Feedback", words)
        return list_records.load(plan.keeper, identity)

    with patch.object(change_page, "send_to_staff", side_effect=[
            change_page.DeliveryUnconfirmed(), change_page.DeliveryConfirmed(), change_page.DeliveryConfirmed()]) as sent:
        pending = save(first)
        recovered = save(first)
        proof.check("a retry completes one pending change delivery",
                    the_list.feedback_requests(pending)[first].state != "sent"
                    and the_list.feedback_requests(recovered)[first].state == "sent" and sent.call_count == 2
                    and sent.call_args_list[0] == sent.call_args_list[1], 0)
        both = save(second)
        again = save(first)
        events = [entry.what for entry in again.log if isinstance(entry.what, list_records.PageFeedback)
                  and words in entry.what.words]
        proof.check("equal change words keep two request IDs and a repeat changes nothing",
                    [notice.request for notice in events] == [first, second] and both == again
                    and all(notice.state == "sent" for notice in events) and sent.call_count == 3, 0)


def _bindings(path: Path) -> list[dict[str, object]]:
    saved = cast(dict[str, list[dict[str, object]]] | list[dict[str, object]], json.loads(path.read_bytes()))
    return saved if isinstance(saved, list) else saved["bindings"]


def _withdrawn_retry(plan: family_move.Plan, proof: Proof, *, restored: bool) -> None:
    """Retry the original journal. Keep the source retry separate from the final move."""
    key, identity, merge = "linus/C4136", "L5698", "ab17f51a"
    path = next(Path(row["path"]) for row in plan.records if row["key"] == key)
    root = change_routing.review_root()
    stamp = datetime.fromisoformat("2026-12-21 13:58")
    journals = [file for file in (root / ".change-publication").glob("*.json")
                if any(b["row"] == "C4136" and b["entry"] == 0 and b["request"] == ""
                       and b["merged"] == "2026-12-21 13:58 · ab17f51a" for b in _bindings(file))]
    step = "restore" if restored else "release"
    if len(journals) != 1:
        proof.check(f"{step} keeps one original journal for {key}", False, 0)
        return
    journal, = journals
    record = staff.snapshot()
    production = change_review.production_doc("linus", record=record)
    cells = next(row for row in change_review.source_snapshot(path).reviewed if row["#"] == "C4136")
    line = Visible(cells["Change"], "Nothing to check", "No change on any page or output",
                   from_record=True, work_item=WorkListItem(identity))
    store = list_records.item_store(plan.keeper)
    before = set(store.folder().glob("L*.md"))
    original = list_records.load(plan.keeper, identity)
    trial = SEALED / "work/source-retry"
    if restored:
        # The source route selects the journal by the paths and the original input of this retry.
        intent = change_review.publication_intent(path, production, merge, [line], "", automatic_image="",
                                                  requested_item=NoWorkListItem.UNNAMED).path
        handoffs = the_list.handoff_index_path()
        files = {journal, intent, path, store.path(identity), store.folder().with_name(".list-projection") / "L5698.json.z",
                 handoffs, handoffs.with_suffix(".stamps"), handoffs.with_suffix(".lock"),
                 root / ".change-image-references.lock"}
        backup.back_up((), trial, sorted(files))
        if journal != intent:
            if intent.exists():
                raise RuntimeError(f"The retry journal already exists at {intent}.")
            _ = journal.rename(intent)
        journal = intent
    try:
        # Keep the temporary table out of Git and the index of row positions.
        with patch.object(change_review, "_commit"), patch.object(change_review, "_refresh_reviewed_ranges"):
            rows = change_review.append_rows(path, [line], stamp.date(), merge, production,
                                             record=record, bind_items=True, added_at=stamp)
        saved = list_records.load(plan.keeper, identity)
        snapshot = change_review.source_snapshot(path)
        matches = [row for row in (*snapshot.pending, *snapshot.reviewed)
                   if row.get("Merged") == cells["Merged"] and row["Change"] == line.change]
        if restored:
            held = saved.reviews.count(key) == 1 and len(matches) == 1 and matches[0].get("Item") == identity
        else:
            held = saved == original and item_changes.cells(saved, key).get("Verdict") == change_review.WITHDRAWN
        # The source route removes its own journal. The moved route marks the journal of an earlier run and keeps it.
        ended = (not journal.exists() if restored else journal.exists()
                 and cast(dict[str, object], json.loads(journal.read_bytes())).get("complete") is True)
        proof.check(f"retry after {step} {'removes' if restored else 'keeps and marks'} the journal of {key}", ended, 0)
        proof.check(f"retry after {step} keeps one withdrawn {key} on {identity}",
                    before == set(store.folder().glob("L*.md")) and held
                    and [change_review.row_id(row) for row in rows] == ["C4136"]
                    and len(matches) == 1 and matches[0].get("Verdict") == change_review.WITHDRAWN, 0)
    finally:
        if restored:
            backup.restore((), trial)
            backup.remove(trial)


def _interrupted_publication(plan: family_move.Plan, proof: Proof) -> None:
    target = the_list.add(plan.keeper, "Check two published entries", owner=plan.keeper, source="proof", changes={})
    before = list_records.load(plan.keeper, target.id)
    path = next(Path(row["path"]) for row in plan.records if row["key"] == "linus/C4136")
    record = staff.snapshot()
    production = change_review.production_doc("linus", record=record)
    request_id = secrets.token_hex(16)
    lines = [Visible(words, "Open the panel", "Both controls.", work_item=WorkListItem(target.id), from_record=True)
             for words in ("Show the first control.", "Show the second control.")]
    journal = change_review.publication_intent(path, production, "", lines, request_id, automatic_image="",
                                               requested_item=NoWorkListItem.UNNAMED).path

    def publish() -> list[str]:
        return change_review.append_rows(path, lines, change_review.today(), "", production, record=record,
                                         bind_items=True, request_id=request_id)

    class BeforeItemSave(Exception):
        pass

    try:
        with patch.object(the_list, "save_item", side_effect=BeforeItemSave):
            _ = publish()
    except BeforeItemSave:
        bindings = _bindings(journal)
        reserved = str(bindings[0]["row"])
        proof.check("the publication reserves the first key before the item save",
                    len(bindings) == 2 and item_changes.native(reserved) and not bindings[1]["row"]
                    and list_records.load(plan.keeper, target.id) == before, 0)
    else:
        proof.check("the publication stops before the item save", False, 0)
        return
    keys = [change_review.row_id(row) for row in publish()]
    saved = list_records.load(plan.keeper, target.id)
    proof.check("publication retry keeps two distinct keys and their own words",
                len(set(keys)) == len(keys) == 2 and keys[0] == reserved and not journal.exists()
                and set(saved.record_details) == set(keys)
                and [(r.evidence_key, r.words) for r in list_records.item_reports(saved)]
                == [(key, line.change) for key, line in zip(keys, lines, strict=True)], 0)


def retry_saved_publication(keeper: staff.StaffId, path: Path, production: Path, record: staff.StaffSnapshot,
                            proof: Proof) -> None:
    """Save one entry, retry the third entry, then finish the original publication."""
    target = the_list.add(keeper, "Check three published entries", owner=keeper, source="proof", changes={})
    request, merge = secrets.token_hex(20), secrets.token_hex(20)
    words = ("Show the first control.", "Show the second control.", "Show the third control.")
    # Pair entries use the source commit and the original entry number for every selection.
    changes = [change_review.PublicationChange(
        Visible(text, "Open the panel", "Three controls.", work_item=WorkListItem(target.id), from_record=True),
        change_review.UnresolvedSource(), keeper, request, "", pair_source=request, entry=number)
        for number, text in enumerate(words, 1)]
    journal = change_review.publication_intent(path, production, merge, [change.item for change in changes], "",
                                               automatic_image="", requested_item=NoWorkListItem.UNNAMED).path
    base = f"change/{keeper}/{target.id}/{merge[:8]}"
    keys = {1: base, 3: base + "-2", 2: base + "-3"}

    def publish(selection: list[change_review.PublicationChange]) -> list[str]:
        rows = change_review.append_rows(path, selection, change_review.today(), merge, production,
                                         record=record, bind_items=True, merge_changes=changes)
        return [change_review.row_id(row) for row in rows]

    def other_items() -> dict[Path, backup.Entry]:
        return {file: backup.entry(file) for file in list_records.folder(keeper).glob("L*.md") if file.stem != target.id}

    before = other_items()
    journals = {file: backup.entry(file) for file in journal.parent.glob("*.json")}

    def matches(entries: tuple[int, ...]) -> bool:
        item = list_records.load(keeper, target.id)
        expected = [keys[number] for number in entries]
        if (other_items() != before or set(item.record_details) != set(expected)
                or Counter(item.reviews) != Counter(expected)):
            return False
        reports = [(report.kind, report.evidence_key, report.words, report.submission_scope)
                   for report in list_records.item_reports(item)]
        if reports != [(list_records.ReportKind.CHANGE, keys[n], words[n - 1], request) for n in entries]:
            return False
        for number in entries:
            details = item.record_details[keys[number]]
            if (details.get("request"), details.get("entry"), details.get("merge")) != (request, number, merge):
                return False
        if {file: backup.entry(file) for file in journal.parent.glob("*.json") if file != journal} != journals:
            return False
        if len(entries) == len(changes):
            return not journal.exists()
        return journal.is_file() and _bindings(journal) == [
            {"request": request, "entry": n, "merged": merge, "row": keys[n] if n in entries else "", "image": ""}
            for n in (1, 2, 3)]

    class AfterItemSave(Exception):
        pass

    save = the_list.save_item

    def interrupt(store: record_store.NumberedRecords, item: list_records.ListItem) -> None:
        save(store, item)
        raise AfterItemSave

    try:
        with patch.object(the_list, "save_item", interrupt):
            _ = publish(changes)
    except AfterItemSave:
        proof.check("the first save keeps entry 1 and the journal for all three entries", matches((1,)), 0)
    else:
        proof.check("the publication stops after the first item save", False, 0)
        return
    partial = publish([changes[2]])
    proof.check("the partial retry gives entry 3 the suffix -2 and keeps entry 2 pending",
                partial == [keys[3]] and matches((1, 3)), 0)
    full = publish(changes)
    proof.check("the full retry gives entry 2 the suffix -3 and removes the journal",
                full == [keys[1], keys[2], keys[3]] and matches((1, 3, 2)), 0)


@list_records.held_list_items()
def _close_efficiencies(plan: family_move.Plan, proof: Proof) -> None:
    """Finish each ledger line through the same writer that closes its List item."""
    keeper = plan.keeper
    prior = list_records.load(keeper, "L1651")
    key = "linus/C2468"
    listing = next(Path(row["path"]).name for row in plan.moved() if row["key"] == key)
    report, = [r for r in list_records.item_reports(prior) if r.kind is list_records.ReportKind.EFFICIENCY]
    name, _, number = report.evidence_key.removeprefix("efficiency/").rpartition("/")

    def finish(ledger: Path, index: int) -> bool:
        changed, line = decision_items.close_ledger_line(
            ledger, index, lambda: candidates.record_ledger_outcome(f"E{index + 1}", "done", "", ledger))
        return changed and " — done " in line and ledger.read_text().splitlines()[index] == line

    verdict = change_review.current_verdict(item_changes.cells(prior, key))
    proof.check("the Efficiency outcome closes L1651 after the backfill closed linus/C2468",
                prior.state is list_records.ItemState.DELIVERED
                and verdict.kind is change_review.ChangeVerdictKind.BACKFILL_CLOSED
                and finish(Path(name), int(number))
                and list_records.load(keeper, prior.id).state is list_records.ItemState.CLOSED, 0)

    cases = ("unchecked change", "event-only fault", "item-only fault", "saved failed verdict")
    ledger = SEALED / "work/efficiency-proof.md"
    _ = ledger.write_text("".join(f"- 2026-12-21 proof: Check the {case} — proposed\n" for case in cases))
    store = list_records.item_store(keeper)
    for index, case in enumerate(cases):
        item = the_list.add(keeper, f"Check the {case}", owner=keeper, source="proof", changes={})
        entry = list_records.ListReport(list_records.ReportKind.EFFICIENCY, f"efficiency/{ledger}/{index}", case)
        item = list_records.with_report(item, entry)
        request_id = secrets.token_hex(16)
        native = f"change/{keeper}/{item.id}/{request_id[:8]}"
        details: new_records.ChangeDetails = {
            "merge": "", "live": "2026-12-21", "check": "Check the page.", "image": "", "production": keeper,
            "producer": keeper, "from_record": True, "listing": listing,
            "request": request_id, "entry": 1, "urgency": ""}
        if case == "saved failed verdict":
            details["verdict"] = {"date": "2026-12-21", "words": VERDICT}
        if case == "event-only fault":
            event = review_events.ReviewLog(the_list.now(), "nate", VERDICT, change_review.LIST_VERDICT_MARK + request_id)
            item = replace(item, log=(*item.log, change_move.event(native, event)))
        if case == "item-only fault":
            fault = list_records.ItemChange(the_list.now(), list_records.ChangeVerdict(native, FAULT),
                                             list_records.CHANGE_VERDICT_SOURCE)
            item = replace(item, log=(*item.log, fault))
        change = list_records.ListReport(list_records.ReportKind.CHANGE, native, "Open the page.", request_id)
        item = replace(list_records.with_report(item, change), reviews=(entry.evidence_key, native),
                       record_details={native: details})
        with store.locked():
            the_list.save_item(store, item)
        saved = list_records.load(keeper, item.id)
        if case == "item-only fault":
            verdict = change_review.current_verdict(item_changes.cells(saved, native))
            proof.check("a ChangeVerdict without a table event reads as failed",
                        verdict.kind is change_review.ChangeVerdictKind.NOT_WORKS and verdict.words == FAULT, 0)
        proof.check(f"the Efficiency line saves and the {case} keeps {item.id} open",
                    finish(ledger, index) and saved.state is not list_records.ItemState.CLOSED
                    and list_records.load(keeper, item.id) == saved, 0)


def _feedback_slots(plan: family_move.Plan) -> set[tuple[str, str]]:
    root = change_routing.review_root()
    feedback: set[tuple[str, str]] = set()
    for row in plan.records:
        key = row["key"]
        path = change_routing.delivery_path(root, Path(row["path"]), key.partition("/")[2])
        if path.is_file():
            slots = cast(dict[str, object], json.loads(path.read_bytes()))
            question = cast(dict[str, str], slots.get("question") or {})
            if question.get("kind") == "feedback":
                feedback.add((key, question["question_id"]))
    return feedback


def _expected_deliveries(plan: family_move.Plan, original: family_move.Inventory) -> set[str]:
    """Read the two original logs before comparing the move with its plan."""
    def decided(who: str, words: str, request: str) -> bool:
        return (request.startswith(change_review.LIST_VERDICT_MARK) or who == change_review.BACKFILL_CLOSER
                or words.startswith((change_review.VALIDATION_FAULT_PREFIX, change_review.WITHDRAWAL_PREFIX)))

    holders = {row["key"]: row["item"] for row in plan.moved()}
    store = list_records.item_store(plan.keeper)
    tasks: dict[str, list_records.ListItem] = {}
    for identity in set(holders.values()):
        fields = original[identity].copy()
        if fields["state"] != list_records.ItemState.NEW:
            continue
        body = fields.pop("$body")
        item = list_records.read_item(store, identity, fields, body)
        if list_records.item_type(item) is list_records.ItemType.TASK:
            tasks[identity] = item
    expected: set[str] = set()
    for path in {Path(row["path"]) for row in plan.moved()}:
        owner = path.stem.removeprefix(change_review.PREFIX)
        for cells in change_review.source_snapshot(path).pending:
            key = owner + "/" + cells["#"]
            item = tasks.get(holders.get(key, ""))
            if item is None or cells.get("Verdict"):
                continue
            details = item.record_details.get(key, {})
            if details.get("withdrawn") or details.get("verdict"):
                continue
            if any(decided(event.who, event.words, event.feedback_request_id)
                   for event in review_events.decode(cells.get("Review log", ""))):
                continue
            for entry in item.log:
                if isinstance(entry.what, list_records.ChangeVerdict) and entry.what.evidence_key == key:
                    break
                extra = dict(entry.extra_keys)
                if extra.get("change") == key and decided(entry.source, str(extra.get("words", entry.what)),
                                                         str(extra.get("request", ""))):
                    break
            else:
                expected.add(item.id)
    return expected


@list_records.held_list_items()
def _check_changes(plan: family_move.Plan, proof: Proof, verdicts: dict[str, str], seen: frozenset[str],
                   feedback: set[tuple[str, str]], marks: Marks, card: str,
                   later: datetime, orders: DueOrders) -> None:
    expected = {4129: 5685, 4130: 5698, 4131: 643, 4132: 5799, 4133: 3153, 4134: 643,
                4135: 5821, 4136: 5698, 1872: 106}
    for number, destination in expected.items():
        key = f"linus/C{number}"
        target = moved_saves.destination(key)
        proof.check(f"{key} opens L{destination}", isinstance(target, list_records.ScannedListRow)
                    and target.keeper == plan.keeper and target.item.number == destination, 0)

    items = {identity: list_records.load(plan.keeper, identity) for identity in {row["item"] for row in plan.moved()}}
    check_marks(plan, proof, marks, card)
    original = cast(family_move.Inventory, json.loads(family_move.inventory_path(plan.family).read_bytes()))
    waiting = _waiting_changes(plan)
    for identity, prompt in waiting.items():
        item = items[identity]
        thread = item.conversation
        state = list_records.ItemState.DELIVERED if identity in plan.delivered else original[identity]["state"]
        turn = list_exchange.ConversationTurn.CLOSED if state == list_records.ItemState.CLOSED else item.producer
        proof.check(f"{identity} is {state} and waits for its producer",
                    item.state == state and thread is not None and thread.turn == turn
                    and prompt not in thread.cancelled and prompt not in thread.replies()
                    and [m.recipient for m in thread.messages if m.id == prompt] == [item.producer], 0)
    closed = [item for item in items.values() if item.state is list_records.ItemState.CLOSED and item.conversation]
    proof.check(f"all {len(closed)} Closed items have a closed conversation",
                all(item.conversation and item.conversation.turn is list_exchange.ConversationTurn.CLOSED for item in closed), 0)
    proof.check(f"the {len(orders)} due orders of the questions on open changes are the same",
                due_orders(plan.keeper, later) == orders, 0)
    stored = {row["key"] for row in plan.records if row["item"] == family_move.STORED}
    saved: dict[str, str] = {}
    _check_done_questions(plan, proof, items)
    verdicts = original_verdicts(plan, original, verdicts)
    withdrawn = {key for key, verdict in verdicts.items() if verdict == change_review.WITHDRAWN}
    saved_feedback: set[tuple[str, str]] = set()
    for row in plan.moved():
        key = row["key"]
        details = items[row["item"]].record_details[key]
        saved_feedback.update((key, tag) for tag in cast(list[str], details.get("feedback_ids", [])))
        verdict = cast(dict[str, str], details.get("verdict", {}))
        saved[key] = verdict.get("words", "")
    proof.check(f"{len(feedback)} feedback slots match {len(saved_feedback)} feedback IDs on items",
                feedback == saved_feedback, 0)
    proof.check(f"{len(withdrawn)} withdrawn changes and {len(stored)} stored rows",
                stored <= withdrawn and {key for key, words in saved.items()
                                         if words == change_review.WITHDRAWN} == withdrawn - stored, 0)
    proof.check("the same changes need a check",
                {key for key, words in verdicts.items() if not words} == {key for key, words in saved.items() if not words}, 0)
    proof.check("the move adds no verdict", saved == {k: v for k, v in verdicts.items() if k not in stored}, 0)
    expected_deliveries = _expected_deliveries(plan, original)
    proof.check(f"all {len(expected_deliveries)} Tasks in the exception reach Delivered",
                expected_deliveries == set(plan.delivered)
                and all(items[key].state is list_records.ItemState.DELIVERED for key in expected_deliveries), 0)
    keys = {list_page.ListRecord(plan.keeper, items[key]).delivery_key for key in plan.delivered}
    proof.check("release adds only the deliveries in the plan", "" not in keys and _seen() == seen | keys, 0)
    reports = [r.kind for r in list_records.item_reports(items["L2014"]) if r.evidence_key == "linus/C2045"]
    proof.check("L2014 keeps both reports", reports == [list_records.ReportKind.VALIDATION, list_records.ReportKind.CHANGE], 0)
    questions = (769, 840, 1195, 2562, 2604, 2699, 2701, 2711, 2913, 3113)
    proof.check("the ten Questions keep their type",
                all(list_records.item_type(items[f"L{n}"]) is list_records.ItemType.QUESTION for n in questions), 0)


def main() -> int:
    if not SEALED.is_dir():
        print("family_move_proof: run this file on a sealed copy (list_copy.py run)", file=sys.stderr)
        return 2
    family = Family(sys.argv[-1])
    if sys.argv[1] == "undo-stop":
        undo_stop(family)
        return 0
    if sys.argv[1] == "held-release":
        return 0 if release_with_hold(family, sys.argv[2], sys.argv[3]) else 1
    if sys.argv[1] == "recover":
        return list_stop.main(["recover"])
    if sys.argv[1] == "die":
        die(family, APPROVED, sys.argv[2], sys.argv[3])
        return 1
    proof = Proof()
    first = ""
    if family is Family.EFFICIENCY:
        from scripts.production import efficiency_move_proof
        first = efficiency_move_proof.command("next")
    try:
        initial = family_move.make_plan(family)
        keys: set[str] = notice_keys(initial) if family is Family.INVESTIGATIONS else set()
        sent_before = source_notices(keys) if family is Family.INVESTIGATIONS else 0
        claim = stop_answer(initial)
        verdict = stop_verdict(initial) if family is Family.CHANGES else None
        asked = tuple(ask_change(initial, verdict.key, closed=closed) for closed in (False, True)) if verdict else ()
        plan = family_move.make_plan(family)
    except family_move.MoveFault as error:
        print(f"FAIL before the first write: {error}", file=sys.stderr)
        return 1
    decisions = open_approved_decisions() if family is Family.PROPOSALS else ()
    marks = show_marks(plan) if family is Family.CHANGES else {}
    card = answer_card(plan) if family is Family.CHANGES else ""
    later = the_list.now() + timedelta(days=2)
    due = due_orders(plan.keeper, later) if family is Family.CHANGES else []
    verdicts = change_move.source_verdicts() if family is Family.CHANGES else {}
    feedback = _feedback_slots(plan) if family is Family.CHANGES else set[tuple[str, str]]()
    forms: OldForms = old_change_forms(plan) if family is Family.CHANGES else {}
    pictures = change_move.picture_files() if family is Family.CHANGES else {}
    seen: frozenset[str] = _seen() if family is Family.CHANGES else frozenset()
    outbox = _outbox() if family is Family.CHANGES else b""
    queue_view = MovedQueueView.read(family) if family in (Family.PROPOSALS, Family.EFFICIENCY) else None
    new = {row["key"] for row in plan.records if row["item"] == "new"}

    def check_verdict(step: str) -> None:
        if verdict:
            proof.check(f"{step} keeps the stopped verdict", verdict.intact(plan.keeper), 0)

    states: dict[str, list_records.ItemState] = {}
    place: tuple[str, str, tuple[str, ...]] = ("", "", ())
    if family is Family.QUESTIONS:
        states = {identity: list_records.load(plan.keeper, identity).state
                  for identity in ("L600", "L1015", "L898", "L901", "L1048", "L1071", "L1077")}
        place = question_place(plan.keeper)
    position: tuple[str, ...] = ("",)
    if family is Family.INVESTIGATIONS:
        position = investigation_place(plan)
        trial = InvestigationRequests.before_move(plan.keeper, position[0])
    else:
        trial = None
    before = content(family)
    family_move.write_map(plan, APPROVED)
    stores = list_stop.read_settings().stores

    def coverage() -> set[Path]:
        return {store.path / name for store in stores for name in backup.scan(store)}

    covered = {store.path / name for store in stores for name in before[store.name]}
    cache: Checksums = {}
    baseline = snapshot(cache)
    print("FILES | step | kind | action | count | example | backup holds it | the restore brings it back")
    writes = family_move.missing_words(plan)
    plan, _ = family_move.with_new_items(plan, writes)
    assert set(writes) == set(plan.writes)
    store = list_records.item_store(plan.keeper)
    targets = {"inventory-temp": family_move.inventory_path(family), "item-temp": store.path(next(iter(writes))),
               "route-temp": store.folder() / list_settings.ROUTES_FILE}
    leftovers: set[Path] = set()
    for point in ("inventory-temp", "item-temp", "first", "last", "switch", "route-temp", "route", "release"):
        allowed = permitted(plan, writes, point)
        target = str(targets[point]) if point in targets else ""
        with subprocess.Popen([sys.executable, "-m", "scripts.production.family_move_proof", "die", point, target, family],
                              cwd=CODE) as process:
            _ = process.communicate()
        # The stopped program can leave a line without its end.
        print(flush=True)
        record = admission.read()
        late = point in ("route", "release")
        expected = (StopState.SWITCHED if late or point == "route-temp" else
                    StopState.CHECKING if point == "switch" else StopState.CHANGING)
        proof.check(f"SIGKILL at {point} leaves the expected stop and route",
                    process.returncode == -signal.SIGKILL and record is not None and record.state is expected
                    and list_settings.is_moved(family) == late, 0)
        if point == "release" and family is Family.CHANGES and plan.delivered:
            delivery_keys = {list_page.ListRecord(plan.keeper, list_records.load(plan.keeper, identity)).delivery_key
                    for identity in plan.delivered}
            seen = seen | delivery_keys
            proof.check("the interrupted release adds only the planned delivery keys", "" not in delivery_keys and _seen() == seen, 0)
            path = change_move.seen_path()
            if path.exists():
                before[str(path)] = {"": backup.entry(path)}
        stopped = snapshot(cache)
        temporary = frozenset(path for path in stopped.keys() - baseline.keys()
                              if target and path.parent == targets[point].parent
                              and path.name.startswith(f".{targets[point].name}.{process.pid}.")
                              and temporary_target(path.name) == targets[point].name)
        proof.check(f"{point} leaves the expected temporary file and clears the previous one",
                    len(temporary) == int(bool(target)) and leftovers.isdisjoint(stopped), 0)
        leftovers.update(temporary)
        held = covered | coverage()
        proof.check(f"the answer stays open with its claim at {point}", claim.intact(plan.keeper), 0)
        check_verdict(point)
        output = io.StringIO()
        with redirect_stdout(output):
            proof.timed(f"recovery at {point}", lambda: list_stop.main(["recover"]) == 0)
        print(output.getvalue(), end="")
        restored = snapshot(cache)
        notices = [line for line in output.getvalue().splitlines() if line.startswith(backup.TEMPORARY_NOTICE)]
        proof.check(f"recovery at {point} names exactly the remaining temporary files",
                    sorted(notices) == sorted(f"{backup.TEMPORARY_NOTICE}{path}" for path in temporary)
                    and all(restored.get(path) == stopped[path] for path in temporary), 0)
        compare(proof, family, point, baseline, stopped, restored, held, allowed, temporary)
        compare(proof, family, f"recover {point}", baseline, restored, restored, held, allowed, temporary, recovery=True)
        proof.check(f"the restore at {point} keeps the stopped answer", claim.intact(plan.keeper), 0)
        check_verdict(f"restore at {point}")
        proof.timed(f"the data and route after {point} match the backup",
                    lambda: content(family) == before and not list_settings.is_moved(family))
        if not proof.passed:
            return 1

    released = permitted(plan, writes, "release")
    # The interrupted release before this step can leave its seen entries.
    full = replace(permitted(plan, writes, "switch"), locks=released.locks, kept=released.kept)

    def fail_route(current: family_move.Plan) -> bool:
        proof.check("the inline failure follows the route write", list_settings.is_moved(current.family), 0)
        return False

    if not family_move.move(family, APPROVED):
        return 1
    if family is Family.CHANGES:
        identity = plan.writes[0]
        store = list_records.item_store(plan.keeper)

        moved = plan.moved()[0]

        def wrong_detail() -> None:
            headers, body = store.read(moved["item"])
            details = cast(dict[str, dict[str, object]], json.loads(headers["record_details"]))
            details[moved["key"]]["check"] = "Wrong check for the proof."
            store.write(moved["item"], {**headers, "record_details": json.dumps(details)}, body)

        proof.timed("the check finds a wrong detail",
                    lambda: fails(family, "history check", store.path(moved["item"]), wrong_detail))
        _wrong_destination(plan, proof)

        def add_event() -> None:
            headers, body = store.read(identity)
            extra = the_list.moved_log_lines((list_records.ItemChange(the_list.now(), "Extra event", "proof"),))
            store.write(identity, headers, body + "\n" + extra)

        proof.timed("the inventory finds a log entry outside the plan",
                    lambda: fails(family, "inventory check", store.path(identity), add_event))
    with patch.object(family_move, "route_matches", fail_route):
        proof.timed("the inline check fails and keeps the stop", lambda: not family_move.release(family) and admission.is_stopped())
    stopped = snapshot(cache)
    held = covered | coverage()
    proof.timed("recover after the failed check", lambda: list_stop.main(["recover"]) == 0)
    restored = snapshot(cache)
    compare(proof, family, "failed check", baseline, stopped, restored, held, released)
    compare(proof, family, "recover check", baseline, restored, restored, held, released, recovery=True)
    proof.check("the restore after the failed check keeps the stopped answer", claim.intact(plan.keeper), 0)
    check_verdict("restore after the failed check")
    proof.timed("recovery restores and releases the List",
                lambda: not admission.is_stopped() and not list_settings.is_moved(family) and content(family) == before)
    if family is Family.CHANGES:
        proof.timed("each old change opens its original destination after recovery", lambda: _restored_changes(plan))
        before_retry = snapshot(cache)
        _withdrawn_retry(plan, proof, restored=True)
        after_retry = snapshot(cache)
        added = after_retry.keys() - before_retry.keys()
        retry_locks = {path for path in added if path.name.endswith(".lock") and after_retry[path]["kind"] == "file"}
        for path in sorted(added - retry_locks):
            print(f"Unexpected addition from the source retry: {path}")
        proof.check("the source retry adds only lock files", added == retry_locks, 0)
        full = replace(full, locks=full.locks | retry_locks)
        released = replace(released, locks=released.locks | retry_locks)
        proof.check("the source retry returns the copy to its restored state", content(family) == before, 0)
        if not proof.passed:
            return 1
    if trial is not None and proof.passed:
        trial.replay(proof, "restore")
        trial = trial.next_partial(plan.keeper, position[0])
        # The saved requests above change their item. The file comparison of the move leaves them out.
        after_saves = snapshot(cache)
        baseline = with_changes(baseline, restored, after_saves)
        restored = after_saves
    views_before: tuple[NateView, NateView, dict[str, str]] | None = None
    if family is Family.INVESTIGATIONS:
        first_view = NateView.read(family)
        first_view.show("before the move")
        views_before = first_view, first_view.expected_release(plan), first_view.answer_chips(plan)
        # The two reads above refresh display copies. The file comparison of the move leaves them out.
        after_reads = snapshot(cache)
        refreshed = sorted(path for path in restored.keys() | after_reads.keys() if restored.get(path) != after_reads.get(path))
        for path in refreshed:
            print(f"Display copy that the proof refreshed: {path}")
        proof.check("the reads of the proof change only display copies",
                    all(path.name == ".list-handoffs.stamps" or path.parent.name == ".list-projection" for path in refreshed), 0)
        baseline = with_changes(baseline, restored, after_reads)
        restored = after_reads
    started = time.monotonic()
    proof.timed("the full move with its check", lambda: family_move.move(family, APPROVED))
    proof.check("the List stays stopped on the source route", admission.is_stopped() and not list_settings.is_moved(family), 0)
    if not proof.passed:
        return 1
    if family is Family.CHANGES:
        proof.check("the move keeps seen entries until release", _seen() == seen, 0)
    proof.timed("the inventory and all checks pass during the stop", lambda: family_move.show_check(family))
    if not proof.passed:
        return 1
    with admission.operation(wait=False) as entered:
        proof.check("the stop blocks server recovery", entered is admission.Admission.STOPPED, 0)
    proof.check("the move keeps the stopped answer", claim.intact(plan.keeper), 0)
    check_verdict("the move")
    compare(proof, family, "move and check", baseline, snapshot(cache), restored, covered | coverage(), full)
    if not proof.passed:
        return 1
    proof.timed("release", lambda: family_move.release(family))
    if family is Family.CHANGES:
        print(f"Full stop through release: {time.monotonic() - started:.2f} s", flush=True)
    compare(proof, family, "released", baseline, snapshot(cache), restored, covered | coverage(), released)
    proof.check("the full move and release clear all three temporary files", all(not path.exists() for path in leftovers), 0)
    proof.check("release keeps the claim for server recovery", claim.intact(plan.keeper), 0)
    check_verdict("release")
    if not proof.passed:
        return 1
    if family is Family.CHANGES:
        proof.check("the move sends no message or phone alert", _outbox() == outbox, 0)
        proof.timed("all named picture files keep their bytes", lambda: change_move.picture_files() == pictures)
        _check_changes(plan, proof, verdicts, seen, feedback, marks, card, later, due)
        check_old_forms(plan, proof, forms)
        orders = question_orders(plan.keeper, the_list.now(), 3, 4, 48)
        for question in asked:
            proof.check(f"the question on {question.key} gets no second order after the move",
                        not any(question.question_id in name for _, name in orders), 0)
    # A view difference must not prevent the startup and answer checks.
    views = Proof()
    if views_before is not None:
        first_view, expected_view, chips = views_before
        actual_view = NateView.read(family)
        actual_view.show("after the release")
        expected_view.compare(actual_view, views, plan, first_view, chips)
    if queue_view is not None:
        # A record that did not name its item shows before the move. Its item hides it after the move, as each other item does.
        after_move = MovedQueueView.read(family)
        queue_view.show("before the move")
        after_move.show("after the release")
        print(f"Records with no item before the move: {sorted(new)}")
        proof.check("The For you count stays the same", queue_view.for_you == after_move.for_you, 0)
        proof.check("The Review page shows the same cards", queue_view.review_page - new == after_move.review_page, 0)
        if new:
            proof.check("/next and the status line hide each record on the List",
                        all(answer.startswith("no ") for answer in after_move.next_answers.values())
                        and not any(after_move.status_line.values()), 0)
        else:
            proof.check("/next gives the same answer in each production", queue_view.next_answers == after_move.next_answers, 0)
            proof.check("The status line gives the same counts", queue_view.status_line == after_move.status_line, 0)
        proof.check("Each active card is hidden, and its item is on the List",
                    not after_move.visible and after_move.hidden == queue_view.hidden + len(queue_view.visible) > 0, 0)
    if family is Family.PROPOSALS:
        after = open_approved_decisions()
        print(f"Open approved style decisions: {len(decisions)} before the move, {len(after)} after the release.")
        proof.check("The same approved style decisions stay open in the same order", bool(decisions) and after == decisions, 0)
    moved_parent = list_records.load(plan.keeper, claim.parent)
    check_released(family, proof)
    if trial is not None:
        proof.check(f"{position[0]} keeps its owner, queue place and Studio display", position == investigation_place(plan), 0)
        trial_store = list_records.item_store(plan.keeper)
        previous, previous_body = trial_store.read(position[0])
        trial.replay(proof, "release")
        # The second stop starts with the sent receipt. Keep the original inventory for all other fields.
        inventory = cast(family_move.Inventory, json.loads(family_move.inventory_path(family).read_bytes()))
        fields, body = trial_store.read(position[0])
        inventory[position[0]] = with_changes(inventory[position[0]], {**previous, "$body": previous_body},
                                               {**fields, "$body": body})
        _ = (SEALED / "work/replay-inventory.json").write_text(json.dumps(inventory))
    if family in (Family.QUESTIONS, Family.INVESTIGATIONS):
        # Repeat the route switch under a new stop. The HTTP saves stay outside the file comparison.
        undo_stop(family, f"move of the {family}")
        deliveries: list[str] = []
        http_forms(plan, proof, claim, keys, sent_before, deliveries)
        if trial is not None:
            proof.check("Server startup repeats neither saved message",
                        all(form["words"] not in text for form in (trial.complete, trial.partial) for text in deliveries), 0)
    if not proof.passed:
        return 1
    if trial is not None:
        investigation_links(plan, proof)
    if family is not Family.CHANGES:
        recover_answer(plan.keeper, moved_parent, claim, proof)
    faults(family, proof)
    proof.timed("the check passes again", lambda: family_move.show_check(family))
    if family is Family.CHANGES:
        if not proof.passed:
            return 1
        undo_stop(family, f"move of the {family}")
        assert verdict
        http_forms(plan, proof, claim, keys, sent_before, [], forms,
                   {*RESERVED_CHANGES, verdict.key, *(q.key for q in asked)})
        if not proof.passed:
            return 1
        recover_answer(plan.keeper, moved_parent, claim, proof)
    if family in (Family.QUESTIONS, Family.CHANGES) and proof.passed:
        # The copy includes showrunner files. The List producer uses a folder.
        keeper = list_settings.active_keeper()
        if keeper and isinstance(keeper.doc, staff.LiveDoc) and not keeper.doc.path.exists():
            keeper.doc.path.mkdir(parents=True, exist_ok=True)
    if family is Family.CHANGES and proof.passed:
        assert verdict
        recover_verdict(plan.keeper, verdict, proof)
        _withdrawn_retry(plan, proof, restored=False)
        _interrupted_publication(plan, proof)
        path = next(Path(row["path"]) for row in plan.records if row["key"] == "linus/C4136")
        record = staff.snapshot()
        retry_saved_publication(plan.keeper, path, change_review.production_doc("linus", record=record), record, proof)
        _close_efficiencies(plan, proof)
        _change_forms(plan, proof)
        for question in asked:
            check_question_orders(plan.keeper, question, proof)
        _released_history(plan, proof)
    if family is Family.INVESTIGATIONS and proof.passed:
        read_investigations(plan, views)
        start_workflows(plan, proof)
        investigation_answer(plan, proof)
    if family is Family.QUESTIONS:
        for identity, state in states.items():
            proof.check(f"{identity} keeps its state", list_records.load(plan.keeper, identity).state is state, 0)
        after = question_place(plan.keeper)
        print(f"L2528 List chip {place[0]} to {after[0]}. For you cards {len(place[2])} to {len(after[2])}.")
        proof.check("L2528 keeps its For you tabs and Needs me filter", place[1:] == after[1:], 0)
        proof.check("L2528 keeps its Answering chip and saved Answered state",
                    place[0] == after[0] == the_list.ListChip.ANSWERING
                    and list_records.load(plan.keeper, "L2528").state is list_records.ItemState.ANSWERED, 0)
        with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()), page_server() as server:
            question_writes(plan.keeper, proof, server)
        old_forms(proof)
    else:
        def post_form(fields: dict[str, str], headers: dict[str, str]) -> None:
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()), page_server() as server:
                _ = request(server, review_page.PAGE_PATH, fields, headers)

        if family is Family.PROPOSALS:
            from scripts.production import proposal_move_proof
            proposal_move_proof.after_release(plan, proof, post_form)
        elif family is Family.EFFICIENCY:
            from scripts.production import efficiency_move_proof
            with patch.object(change_page, "send_to_staff", return_value=change_page.DeliveryConfirmed()), page_server() as server:
                def post_efficiency(fields: dict[str, str], headers: dict[str, str]) -> None:
                    _ = request(server, review_page.PAGE_PATH, fields, headers)

                efficiency_move_proof.after_release(family_move.read_plan(family), proof, first, post_efficiency,
                                                    (BOX_ADDRESS, server.server_port))
    return 0 if proof.passed and views.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
