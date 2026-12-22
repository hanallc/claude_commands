"""The proof of a family move on the real data of a sealed copy. It runs only in the box:

`list_copy.py run -- ~/.claude/scripts/lib/py ~/.claude/scripts/production/family_move_proof.py questions`

It ends a move with SIGKILL and recovers it, makes the full move, and proves that the check finds each kind of fault.
Exit 0 only when each check passes.
"""
from __future__ import annotations

import html
import json
import os
import re
import secrets
import signal
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cache
from http.client import HTTPConnection
from threading import Thread
from typing import cast
from urllib.parse import urlencode
from pathlib import Path
from unittest.mock import patch

from scripts.for_you.action import ActionListItem
from scripts.list_copy.box import BOX_ADDRESS, SEALED
from scripts.list_stop import admission, backup, list_stop
from scripts.list_stop.admission import StopState
from scripts.list_stop.proof import Proof
from scripts.production import investigation, list_workflows, obsolete_records
from scripts.production import family_move, list_exchange, list_records, list_settings, record_store, staff, the_list, update_registration
from scripts.production.list_settings import Family, Route
from scripts.review_links import answer_sources, change_browser, change_page, for_you, list_page, moved_saves, page_frame
from scripts.review_links import review_items, review_link, review_page, save_receipts, send_hold, serve, studio_page

CODE = Path(__file__).resolve().parents[2]
APPROVED = SEALED / "work/approved.json"


def content(family: Family) -> dict[str, backup.Entries]:
    saved = {store.name: backup.scan(store) for store in list_stop.read_settings().stores}
    for path in (family_move.plan_path(family), family_move.inventory_path(family), family_move.report_path(family)):
        if path.exists():
            saved[str(path)] = {"": backup.entry(path)}
    return saved


def die(family: Family, approved: Path, point: str) -> None:
    """End the process at one write boundary in the sealed copy."""
    def end() -> None:
        os.kill(os.getpid(), signal.SIGKILL)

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


def request(server: serve.ReviewLinksServer, path: str, fields: dict[str, str], headers: dict[str, str],
            expected: int = 200) -> dict[str, object]:
    origin = f"http://{BOX_ADDRESS}:{server.server_port}"
    connection = HTTPConnection(BOX_ADDRESS, server.server_port, timeout=120)
    try:
        connection.request("POST" if fields else "GET", path, urlencode(fields) if fields else None,
                           {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded", **headers})
        with connection.getresponse() as response:
            body = response.read()
            if response.status != expected:
                raise RuntimeError(f"Proof request to {path} returned {response.status}, expected {expected}.")
            return cast(dict[str, object], json.loads(body))
    finally:
        connection.close()


def stop_command(*args: str) -> bool:
    """Only the child holds admission. The parent serves the waiting form."""
    return subprocess.run([sys.executable, "-m", "scripts.production.family_move_proof", *args],
                          cwd=CODE, check=False).returncode == 0


def undo_stop(family: Family) -> None:
    plan = family_move.read_plan(family)
    with list_stop.list_stop("Undo proof") as stop:
        stop.back_up([family_move.plan_path(family), family_move.inventory_path(family), family_move.report_path(family)])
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


def http_forms(plan: family_move.Plan, proof: Proof) -> None:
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

    with patch.object(change_page, "send_to_staff", new=accept), page_server() as server:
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
                    proof.timed("release", lambda: stop_command("held-release", linked["item"], words, plan.family))
                else:
                    proof.timed("recover while Undo holds the form", lambda: stop_command("recover", plan.family)
                                and list_settings.is_moved(plan.family))
                if not proof.passed:
                    return
                _ = server.send_holds.send_now(hold)
                outcome = server.send_holds.result(hold, wait=120)
                if not isinstance(outcome, send_hold.HeldResponse):
                    raise RuntimeError(f"The held {kind} form has no response.")
                result = request(server, f"{send_hold.HOLD_PATH}/{hold}", {}, {})
            saved = notices(words)
            proof.check(f"the {kind} form saves and sends its words once",
                        bool(result.get("studio_url")) and len(saved) == 1 and saved[0].state == "sent"
                        and saved[0].words.count(words) == 1 and sum(words in text for text in deliveries) == 1, 0)
            if kind == "release":
                check_released(plan.family, proof)
            if not proof.passed:
                return


def check_released(family: Family, proof: Proof) -> None:
    released = content(family)
    proof.timed("recovery after release cannot restore old data",
                lambda: stop_command("recover", family) and content(family) == released and list_settings.is_moved(family))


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


def investigation_place(plan: family_move.Plan) -> tuple[str, ...]:
    """Compare the same open item and its Studio display on both routes."""
    for row in plan.moved():
        if row["open"]:
            item = list_records.load(plan.keeper, row["item"])
            if item.state is list_records.ItemState.QUEUED and not isinstance(item.owner, list_records.UnassignedOwner):
                page = list_page.action_state(plan.keeper, item)
                position = family_move.inventory(plan)[item.id]["$place"]
                return item.id, str(item.owner), item.state.value, position, page.get("reply_chip", ""), page.get("needs_me", "")
    raise ValueError("The sealed copy has no queued investigation.")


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
        die(family, APPROVED, sys.argv[2])
        return 1
    proof = Proof()
    try:
        plan = family_move.make_plan(family)
    except family_move.MoveFault as error:
        print(f"FAIL before the first write: {error}", file=sys.stderr)
        return 1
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
    for point in ("first", "last", "switch", "route", "release"):
        process = subprocess.run([sys.executable, "-m", "scripts.production.family_move_proof", "die", point, family],
                                 cwd=CODE, check=False)
        record = admission.read()
        late = point in ("route", "release")
        expected = StopState.SWITCHED if late else StopState.CHECKING if point == "switch" else StopState.CHANGING
        proof.check(f"SIGKILL at {point} leaves the expected stop and route",
                    process.returncode == -signal.SIGKILL and record is not None and record.state is expected
                    and list_settings.is_moved(family) == late, 0)
        proof.timed(f"recovery at {point}", lambda: list_stop.main(["recover"]) == 0)
        proof.timed(f"the data and route after {point} match the backup",
                    lambda: content(family) == before and not list_settings.is_moved(family))
        if not proof.passed:
            return 1

    def fail_route(current: family_move.Plan) -> bool:
        proof.check("the inline failure follows the route write", list_settings.is_moved(current.family), 0)
        return False

    if not family_move.move(family, APPROVED):
        return 1
    with patch.object(family_move, "route_matches", fail_route):
        proof.timed("the inline check fails and keeps the stop", lambda: not family_move.release(family) and admission.is_stopped())
    proof.timed("recover after the failed check", lambda: list_stop.main(["recover"]) == 0)
    proof.timed("recovery restores and releases the List",
                lambda: not admission.is_stopped() and not list_settings.is_moved(family) and content(family) == before)
    if trial is not None and proof.passed:
        trial.replay(proof, "restore")
        trial = trial.next_partial(plan.keeper, position[0])
    proof.timed("the full move with its check", lambda: family_move.move(family, APPROVED))
    proof.check("the List stays stopped on the source route", admission.is_stopped() and not list_settings.is_moved(family), 0)
    if not proof.passed:
        return 1
    proof.timed("the inventory and all checks pass during the stop", lambda: family_move.show_check(family))
    if not proof.passed:
        return 1
    if family in (Family.QUESTIONS, Family.INVESTIGATIONS):
        http_forms(plan, proof)
    else:
        proof.timed("release", lambda: family_move.release(family))
    if not proof.passed:
        return 1
    if trial is not None:
        proof.check(f"{position[0]} keeps its owner, queue place and Studio display", position == investigation_place(plan), 0)
        trial.replay(proof, "release")
        investigation_links(plan, proof)
    elif family is not Family.QUESTIONS:
        check_released(family, proof)
    faults(family, proof)
    proof.timed("the check passes again", lambda: family_move.show_check(family))
    if family is Family.INVESTIGATIONS and proof.passed:
        start_workflows(plan, proof)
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
    return 0 if proof.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
