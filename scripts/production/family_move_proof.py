"""The proof of a family move on the real data of a sealed copy. It runs only in the box:

`list_copy.py run -- ~/.claude/scripts/lib/py ~/.claude/scripts/production/family_move_proof.py questions`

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
from http.client import HTTPConnection
from http.server import HTTPServer
from threading import Event, Thread
from typing import cast
from urllib.parse import urlencode
from pathlib import Path
from unittest.mock import patch

from scripts.for_you.action import ActionListItem
from scripts.lib.atomic_file import temporary_target
from scripts.lib.showrunner_state import state_root
from scripts.list_copy import manifest
from scripts.list_copy.box import BOX_ADDRESS, SEALED
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import StopState
from scripts.list_stop.proof import Proof
from scripts.production import family_move, list_exchange, list_records, list_settings, next_item, record_store, staff, the_list, update_registration
from scripts.production.list_settings import Family, Route
from scripts.review_links import answer_sources, change_browser, change_page, console, for_you, list_page, moved_saves, page_frame
from scripts.review_links import review_items, review_link, review_page, send_hold, serve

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


def permitted(plan: family_move.Plan, writes: dict[str, family_move.ItemWrite], point: str) -> Permitted:
    """Use the approved items and the actual order of the planned writes."""
    family = plan.family
    store = list_records.item_store(plan.keeper)
    locks = {state_root() / admission.GATE_LOCK, state_root() / admission.ADMISSION_LOCK}
    if point == "inventory-temp":
        return Permitted(set(), set(), locks)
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
    return Permitted(items, files, locks)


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
class StoppedAnswer:
    parent: str
    question: list_records.AgentQuestion
    path: Path
    original: bytes
    child: int

    def intact(self, keeper: staff.StaffId) -> bool:
        return (self.path.is_file() and self.path.read_bytes() == self.original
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
        return StoppedAnswer(item.id, question, claim, original, cast(int, json.loads(original)["number"]))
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


def content(family: Family) -> dict[str, backup.Entries]:
    saved = {store.name: backup.scan(store) for store in list_stop.read_settings().stores}
    for path in family_move.backup_files(family):
        if path.exists():
            saved[str(path)] = {"": backup.entry(path)}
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


def faults(family: Family, proof: Proof) -> None:
    """Test each line of the move check with a fault in the copy."""
    plan = family_move.read_plan(family)
    moved = plan.moved()[0]
    source = Path(moved["path"])
    item = list_records.load(plan.keeper, moved["item"])
    store = list_records.item_store(plan.keeper)
    path = store.path(item.id)
    routes = list_records.folder(plan.keeper) / list_settings.ROUTES_FILE
    saved_plan = family_move.plan_path(family)
    steps = family_move.FAMILY_MOVES[family]
    members = staff.snapshot()
    for row in plan.moved():
        current = list_records.load(plan.keeper, row["item"])
        link = steps.inspect(plan, row, current, members, current).link
        if isinstance(link, Path):
            proof.timed("the check finds a missing question number link",
                        lambda path=link: fails(family, "number link check", path, path.unlink))
            break
    else:
        print(f"SKIP missing number link: no registered record in {family}")

    def change_destination() -> None:
        wrong = moved.copy()
        wrong["item"] = "L2" if moved["item"] == "L1" else "L1"
        family_move.write_plan(replace(plan, records=(wrong, *(row for row in plan.records if row != moved))))

    for label, name, file, change in (
            ("a missing old file", "source count", source, source.unlink),
            ("a changed old file", "source count", source, lambda: steps.change_source(moved)),
            ("a missing item", "destination count", path, path.unlink),
            ("a changed history", "history check", path, lambda: steps.change_history(plan.keeper, item.id)),
            ("a wrong route setting", "route check", routes,
             lambda: list_settings.write_routes(routes.parent, {family: Route.SOURCE})),
            ("an old link to a wrong item", "route check", saved_plan, change_destination)):
        proof.timed(f"the check finds {label}", lambda n=name, f=file, c=change: fails(family, n, f, c))


def question_place(keeper: staff.StaffId) -> tuple[str, str, tuple[str, ...]]:
    item = list_records.load(keeper, "L2528")
    page = list_page.action_state(keeper, item)
    tabs = tuple(row.tab for row in for_you.read(read_only=True, include_running_revision=False).open_rows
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
        return family_move.release(family)


def changed_paths(step: str, before: dict[str, backup.Entries], after: dict[str, backup.Entries]) -> None:
    roots = {store.name: store.path for store in list_stop.read_settings().stores}
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name, {}), after.get(name, {})
        for path in sorted(old.keys() | new.keys()):
            if old.get(path) != new.get(path):
                print(step, roots.get(name, Path(name)) / path, flush=True)


def http_forms(plan: family_move.Plan, proof: Proof, claim: StoppedAnswer) -> None:
    """Use the page handlers and the Undo store. Stop delivery only at the staff boundary."""
    root = review_link.review_root()
    linked = next(row for row in plan.moved()[1:] if row["group"] == "history")
    key = linked["key"]
    browser = change_page.ReviewBrowser(*change_browser.browser_manifest(change_page.console_folder(root)))
    token = change_browser.row_token(browser, key)
    deliveries: list[str] = []

    def accept(recipient: staff.StaffId, sender: str, message: str, **options: str) -> change_page.DeliveryConfirmed:
        assert recipient and sender and options
        deliveries.append(message)
        return change_page.DeliveryConfirmed()

    def notices(words: str) -> list[list_records.PageFeedback]:
        item = list_records.load(plan.keeper, linked["item"])
        return [entry.what for entry in item.log if isinstance(entry.what, list_records.PageFeedback)
                and words in entry.what.words]

    recovered = Event()
    recover = list_page.recover_pending

    def startup(ledger: Path, *, send_notice: Callable[[list_page.ListFeedbackDelivery], object],
                stopping: Callable[[], bool]) -> None:
        before = content(plan.family)
        recover(ledger, send_notice=send_notice, stopping=stopping)
        changed_paths("List startup recovery changed", before, content(plan.family))
        recovered.set()

    with (patch.object(change_page, "send_to_staff", new=accept),
          patch.object(list_page, "recover_pending", startup), page_server() as server):
        for kind in ("release", "direct", "recover"):
            words = f"Keep the {kind} proof layout."
            fields = {"row": key, "token": token, "outcome": "answer", "feedback": words}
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
                _ = request(server, review_page.PAGE_PATH, fields, headers, 202)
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
            saved = notices(words)
            proof.check(f"the {kind} form saves and sends its words once",
                        bool(result.get("studio_url")) and len(saved) == 1 and saved[0].state == "sent"
                        and saved[0].words.count(words) == 1 and sum(words in text for text in deliveries) == 1, 0)
            if kind == "release":
                proof.timed("server startup completes the answer after release",
                            lambda: recovered.wait(120) and not claim.path.exists())
                check_released(plan.family, proof)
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


@dataclass(frozen=True)
class NateView:
    """What nate sees of a family: the /next answers, the status line, the Review page and the For you count."""
    next_answers: dict[str, str]
    status_line: dict[str, int]
    review_page: frozenset[str]
    for_you: int
    hidden: int
    visible: frozenset[str]

    @classmethod
    def read(cls, family: Family) -> NateView:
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
    claim = stop_answer(family_move.make_plan(family))
    plan = family_move.make_plan(family)
    seen = None if family is Family.QUESTIONS else NateView.read(family)
    new = {row["key"] for row in plan.records if row["item"] == "new"}
    before = content(family)
    states: dict[str, list_records.ItemState] = {}
    place: tuple[str, str, tuple[str, ...]] = ("", "", ())
    if family is Family.QUESTIONS:
        states = {identity: list_records.load(plan.keeper, identity).state
                  for identity in ("L600", "L1015", "L898", "L901", "L1048", "L1071", "L1077")}
        place = question_place(plan.keeper)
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
        proof.timed(f"the data and route after {point} match the backup",
                    lambda: content(family) == before and not list_settings.is_moved(family))
        if not proof.passed:
            return 1

    full = permitted(plan, writes, "switch")
    released = permitted(plan, writes, "release")

    def fail_route(current: family_move.Plan) -> bool:
        proof.check("the inline failure follows the route write", list_settings.is_moved(current.family), 0)
        return False

    if not family_move.move(family, APPROVED):
        return 1
    with patch.object(family_move, "route_matches", fail_route):
        proof.timed("the inline check fails and keeps the stop", lambda: not family_move.release(family) and admission.is_stopped())
    stopped = snapshot(cache)
    held = covered | coverage()
    proof.timed("recover after the failed check", lambda: list_stop.main(["recover"]) == 0)
    restored = snapshot(cache)
    compare(proof, family, "failed check", baseline, stopped, restored, held, released)
    compare(proof, family, "recover check", baseline, restored, restored, held, released, recovery=True)
    proof.check("the restore after the failed check keeps the stopped answer", claim.intact(plan.keeper), 0)
    proof.timed("recovery restores and releases the List",
                lambda: not admission.is_stopped() and not list_settings.is_moved(family) and content(family) == before)
    proof.timed("the full move with its check", lambda: family_move.move(family, APPROVED))
    proof.check("the List stays stopped on the source route", admission.is_stopped() and not list_settings.is_moved(family), 0)
    if not proof.passed:
        return 1
    proof.timed("the inventory and all checks pass during the stop", lambda: family_move.show_check(family))
    if not proof.passed:
        return 1
    with admission.operation(wait=False) as entered:
        proof.check("the stop blocks server recovery", entered is admission.Admission.STOPPED, 0)
    proof.check("the move keeps the stopped answer", claim.intact(plan.keeper), 0)
    compare(proof, family, "move and check", baseline, snapshot(cache), restored, covered | coverage(), full)
    if not proof.passed:
        return 1
    proof.timed("release", lambda: family_move.release(family))
    compare(proof, family, "released", baseline, snapshot(cache), restored, covered | coverage(), released)
    proof.check("the full move and release clear all three temporary files", all(not path.exists() for path in leftovers), 0)
    proof.check("release keeps the claim for server recovery", claim.intact(plan.keeper), 0)
    if not proof.passed:
        return 1
    if seen is not None:
        # A record that did not name its item shows before the move. Its item hides it after the move, as each other item does.
        after_move = NateView.read(family)
        seen.show("before the move")
        after_move.show("after the release")
        print(f"Records with no item before the move: {sorted(new)}")
        proof.check("The For you count stays the same", seen.for_you == after_move.for_you, 0)
        proof.check("The Review page shows the same cards", seen.review_page - new == after_move.review_page, 0)
        if new:
            proof.check("/next and the status line hide each record on the List",
                        all(answer.startswith("no ") for answer in after_move.next_answers.values())
                        and not any(after_move.status_line.values()), 0)
        else:
            proof.check("/next gives the same answer in each production", seen.next_answers == after_move.next_answers, 0)
            proof.check("The status line gives the same counts", seen.status_line == after_move.status_line, 0)
        proof.check("Each active card is hidden, and its item is on the List",
                    not after_move.visible and after_move.hidden == seen.hidden + len(seen.visible) > 0, 0)
    moved_parent = list_records.load(plan.keeper, claim.parent)
    check_released(family, proof)
    if family is Family.QUESTIONS:
        # Repeat the route switch under a new stop. The HTTP saves stay outside the file comparison.
        undo_stop(family, f"move of the {family}")
        http_forms(plan, proof, claim)
    if not proof.passed:
        return 1
    recover_answer(plan.keeper, moved_parent, claim, proof)
    faults(family, proof)
    proof.timed("the check passes again", lambda: family_move.show_check(family))
    if family is Family.QUESTIONS:
        for identity, state in states.items():
            proof.check(f"{identity} keeps its state", list_records.load(plan.keeper, identity).state is state, 0)
        after = question_place(plan.keeper)
        print(f"L2528 List chip {place[0]} to {after[0]}. For you cards {len(place[2])} to {len(after[2])}.")
        proof.check("L2528 keeps its For you tabs and Needs me filter", place[1:] == after[1:], 0)
        proof.check("L2528 keeps its Answering chip and saved Answered state",
                    place[0] == after[0] == the_list.ListChip.ANSWERING
                    and list_records.load(plan.keeper, "L2528").state is list_records.ItemState.ANSWERED, 0)
        # The copy includes showrunner files. The List producer uses a folder.
        keeper = list_settings.active_keeper()
        if keeper and isinstance(keeper.doc, staff.LiveDoc) and not keeper.doc.path.exists():
            keeper.doc.path.mkdir(parents=True, exist_ok=True)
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
    return 0 if proof.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
