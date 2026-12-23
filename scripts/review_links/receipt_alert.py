"""Check the receipts of saved messages and Plan approvals."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import threading
import time
from dataclasses import replace
from enum import Enum
from pathlib import Path
from typing import NotRequired, TypedDict, cast
from urllib.parse import parse_qsl, urlsplit

from scripts.lib import atomic_file, conf
from scripts.production import change_review, duty_alert, list_destination, list_records, producer_map, record_store, staff, the_list
from scripts.review_links import change_page, go_ledger, page_frame, send_hold
from scripts.review_links.change_page import send_to_staff as send_to_staff
from scripts.review_links.review_keys import review_delivery_key
from scripts.review_links.send_hold import AlertRoute as AlertRoute

LIST_WAIT = ".review-link-receipt-"
MESSAGE_WAIT = ".review-link-message-receipt-"
_pending: set[Path] = set()
_watch_lock = threading.RLock()
_checks = threading.Lock()


def _late(start: float) -> bool:
    settings = conf.read_or_repository("review_links", missing_keys_from_repository=True)
    return time.time() - start >= 60 * settings.whole("save.receipt_alert_minutes")


type _AlertOwner = staff.StaffId | producer_map.NoRow


def _route(owner: _AlertOwner, key: str) -> AlertRoute | None:
    members = staff.snapshot()
    target = None
    if isinstance(owner, str):
        target = members.by_id(owner)
        if (target is None or target.kind not in ("producer", "test_producer")
                or target not in staff.active(members, target.kind)):
            mapped = producer_map.producer_for(owner, members)
            target = mapped.producer if isinstance(mapped, producer_map.MappedProducer) else None
    if target is None:
        route = duty_alert.configured(conf.read("review_links"), "unrouted_alert_recipient", members)
        target = members.by_id(route.staff_id)
        if route.missing_duty is not None or target is None:
            return None
    if target.name.casefold() == "nate" or target.id.casefold() == "nate":
        return None
    return AlertRoute(key=key, recipient=target.id)


def _notify(route: AlertRoute, text: str) -> bool:
    target = staff.snapshot().by_id(staff.StaffId(route["recipient"]))
    if target is None or target.name.casefold() == "nate" or target.id.casefold() == "nate":
        return False
    result = send_to_staff(target.id, change_page.SENDER, text, key=route["key"], purpose="alert")
    return isinstance(result, change_page.DeliveryConfirmed)


def _message(title: str, source: Path, row: str, recipients: list[staff.StaffId], *, change: bool = False) -> str:
    where = "with the change" if change else "in the item"
    return "\n".join((title, f"List: {source}", f"Row: {row}", f"Recipient: {', '.join(recipients)}",
                      "Last error: The sender has not confirmed delivery.",
                      f"The user's answer is saved {where}. Read it there. No second message goes out."))


def check_approvals(holds: send_hold.Holds, *, stopped: bool) -> None:
    """Start a new hour when the List admits a stopped press."""
    with _checks:
        for key, saved in holds.open_saves().items():
            try:
                if "approval_alert" in saved or urlsplit(saved["path"]).path not in (
                        page_frame.LIST_PAGE_PATH, page_frame.STUDIO_PAGE_PATH):
                    continue
                fields = dict(parse_qsl(base64.b64decode(saved["body"]).decode(), keep_blank_values=True))
                if fields.get("action") != "approve-plan":
                    continue
                start = saved.get("approval_since")
                if stopped or start is None or start == "stopped":
                    if not stopped or start != "stopped":
                        saved["approval_since"] = "stopped" if stopped else time.time()
                        _ = holds.update_approval(key, saved)
                    continue
                if not _late(start):
                    continue
                keeper, row = staff.StaffId(fields["keeper"]), fields["id"]
                source = list_records.folder(keeper) / f"{row}.md"
                route = saved.get("approval_route")
                if route is None:
                    alert = review_delivery_key(source, row, key, purpose="approval")
                    route = _route(list_records.load(keeper, row).producer, alert)
                    if route is None:
                        continue
                    saved["approval_route"] = route
                text = "\n".join(("An approval needs attention", f"List: {source}", f"Row: {row}",
                                  "Last error: The approval has not finished.", "The press is saved. The server repeats it."))
                if holds.update_approval(key, saved) and _notify(route, text):
                    saved["approval_alert"] = route["key"]
                    _ = holds.update_approval(key, saved)
            except Exception as error:
                print(f"review-links approval {key}: {error}", file=sys.stderr)


class _MissingItem(Exception):
    """The List no longer has the item that owns the message."""


def _item_owner(keeper: staff.StaffId, row: str) -> staff.StaffId:
    try:
        return list_records.load(keeper, row).producer
    except list_records.ListError as error:
        if record_store.saved_path_exists(list_records.folder(keeper) / f"{row}.md"):
            raise
        raise _MissingItem(row) from error


def _linked_owner(item: str, fallback: staff.StaffId) -> tuple[_AlertOwner, bool]:
    if re.fullmatch(r"L[0-9]+", item):
        keeper = record_store.list_keeper(conf.read_or_repository("console"), staff.snapshot())
        if keeper is None:
            return producer_map.NO_ROW, False
        return _item_owner(keeper.id, item), False
    return fallback, True


def _source_owner(page: change_page.ReviewPage, row: str, recipients: list[staff.StaffId]) -> tuple[_AlertOwner, bool]:
    source = page.review_list
    if source.parent.name == "list" and re.fullmatch(r"L[0-9]+", source.stem):
        return _item_owner(staff.StaffId(source.parent.parent.name), source.stem), False
    if isinstance(page, change_page.ReviewMessagePage):
        feedback = page.saved.get("action_feedback")
        if feedback is not None and "linked_item" in feedback:
            return _linked_owner(feedback["linked_item"], staff.StaffId(page.saved["owner"]))
    if isinstance(page, (change_page.ReviewMessagePage, change_page.UserQuestionPage)):
        if source.is_file():
            header = record_store.read_header(source, keys=frozenset({"list_destination"}))
            if destination := header.get("list_destination"):
                link = list_destination.ListDestination.decode(destination[0])
                return _item_owner(link.keeper, f"L{link.number}"), False
        return staff.StaffId(page.saved["owner"]), False
    if source.name.startswith(change_review.PREFIX):
        snapshot = change_review.review_snapshot(source, selected_rows=frozenset({row}))
        item = next((record.get(change_review.ITEM, "") for record in (*snapshot.pending, *snapshot.reviewed)
                     if record["#"] == row), "")
        return _linked_owner(item, recipients[0])
    return recipients[0], True


def watch_dispatch(path: Path) -> None:
    with _watch_lock:
        _pending.add(path)


class _HeldMessage(TypedDict):
    source: str
    row: str
    attempt: str
    held_at: float
    held_recipients: list[staff.StaffId]
    alert_route: NotRequired[AlertRoute]
    receipt_alert: NotRequired[str]


class HeldListSend(TypedDict):
    keeper: staff.StaffId
    row: str
    attempt: str
    held_at: float
    title: str
    go: bool
    # A Go and its separate next step share one alert. Each send has its own receipt key.
    waiting: dict[str, list[staff.StaffId]]
    accepted: dict[str, list[staff.StaffId]]
    alert_route: NotRequired[AlertRoute]
    receipt_alert: NotRequired[str]


def _save_watch(path: Path, held: _HeldMessage | HeldListSend) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text_atomic(path, json.dumps(held), new_file_mode=0o600)
    _pending.add(path)


def watch_message(status: change_page.DeliveryStatus, delivery: change_page.MessageDelivery,
                  recipients: tuple[staff.StaffId, ...]) -> None:
    """Keep each attempt separate from the result that the page shows."""
    source, row, attempt = delivery.page.review_list, delivery.row, delivery.attempt
    key = review_delivery_key(source, row, attempt)
    path = status.root / (MESSAGE_WAIT + hashlib.sha256(key.encode()).hexdigest() + ".json")
    with _watch_lock:
        try:
            held = cast(_HeldMessage, change_page.stored_record(path))
        except FileNotFoundError:
            held = _HeldMessage(source=str(source), row=row, attempt=attempt, held_at=time.time(), held_recipients=[])
        held["held_recipients"] = list(dict.fromkeys((*held["held_recipients"], *recipients)))
        _save_watch(path, held)


def _check_message(status: change_page.DeliveryStatus, path: Path) -> None:
    held = cast(_HeldMessage, change_page.stored_record(path))
    source, row, attempt = Path(held["source"]), held["row"], held["attempt"]
    page = status.metadata_page(change_page.ReviewPage(source, source.parent, (row,), ""))
    key = review_delivery_key(source, row, attempt)
    waiting = [target for target in held["held_recipients"] if not staff.delivery_recorded(target, key)]
    # Action feedback uses the saved Review message as its source.
    feedback = isinstance(page, change_page.ReviewMessagePage) and "action_feedback" in page.saved
    if (not waiting or (not feedback and not record_store.saved_path_exists(source))
            or change_page.answered_submission_notice(page)):
        _remove(path, held)
        return
    try:
        owner, change = _source_owner(page, row, held["held_recipients"])
    except _MissingItem:
        _remove(path, held)
        return
    if "receipt_alert" in held or not _late(held["held_at"]):
        return
    text = _message("Change review delivery needs attention", source, row, waiting, change=change)
    _alert_watch(path, held, owner, source, text)


def _alert_watch(path: Path, held: _HeldMessage | HeldListSend, owner: _AlertOwner, source: Path, text: str) -> None:
    route = held.get("alert_route") or _route(owner, review_delivery_key(
        source, held["row"], held["attempt"], purpose="receipt"))
    if route is None:
        return
    with _watch_lock:
        if change_page.stored_record(path) != held:
            return
        if "alert_route" not in held:
            held["alert_route"] = route
            _save_watch(path, held)
    if _notify(route, text):
        with _watch_lock:
            current = cast(_HeldMessage | HeldListSend, change_page.stored_record(path))
            if current.get("alert_route") == route:
                current["receipt_alert"] = route["key"]
                _save_watch(path, current)


def _check_dispatch(status: change_page.DeliveryStatus, path: Path) -> None:
    with status.locked():
        fields = cast(change_page.StoredDeliveryCloseout, change_page.stored_record(path))
        dispatch = fields.get("review_dispatch")
        if dispatch is None or not dispatch.get("held"):
            return
        source, row, attempt = Path(fields["review_list"]), fields["row"], dispatch["attempt"]
        page = status.metadata_page(change_page.ReviewPage(source, source.parent, (row,), ""))
        slots = status.slots(page, row)
        intent = next((entry for entry in slots.intents() if entry.attempt == attempt), None)
        if intent is None:
            return
        recipients = dispatch.get("held_recipients", list(intent.recipients))
        delivery = change_page.MessageDelivery(page, row, tuple(recipients), "", attempt)
        if dispatch["state"] == "finished":
            status.finish_intent_locked(delivery, slots, intent)
            return
        key = review_delivery_key(source, row, attempt)
        waiting = [target for target in recipients if not staff.delivery_recorded(target, key)]
        if (recipients and not waiting) or change_page.answered_submission_notice(page):
            status.record_result_locked(delivery, change_page.NoFailedDelivery())
            status.finish_intent_locked(delivery, slots, intent)
            return
        watch_dispatch(path)
        if "held_at" not in dispatch:
            dispatch["held_at"] = time.time()
            status.write_closeout(path, fields)
        if "receipt_alert" in dispatch or not waiting or not _late(dispatch["held_at"]):
            return
        owner, change = _source_owner(page, row, recipients)
        route = dispatch.get("alert_route")
        if route is None:
            route = _route(owner, review_delivery_key(source, row, attempt, purpose="receipt"))
            if route is None:
                return
            dispatch["alert_route"] = route
            status.write_closeout(path, fields)
    text = _message("Change review delivery needs attention", source, row, waiting, change=change)
    if _notify(route, text):
        with status.locked():
            fields = status.closeout_fields(page, row)
            current = fields.get("review_dispatch")
            if current is not None and current["attempt"] == attempt:
                current["receipt_alert"] = route["key"]
                status.write_closeout(path, fields)


def check_messages(status: change_page.DeliveryStatus) -> None:
    """Scan once. Each sender registers new holds for all server objects."""
    with _checks:
        with _watch_lock:
            if not status.receipts_scanned:
                for prefix in (change_page.CLOSEOUT_PREFIX, LIST_WAIT, MESSAGE_WAIT):
                    _pending.update(status.root.glob(prefix + "*.json"))
                status.receipts_scanned = True
            paths = [path for path in _pending if path.parent == status.root]
        for path in paths:
            try:
                if path.name.startswith(LIST_WAIT):
                    _check_list(path)
                elif path.name.startswith(MESSAGE_WAIT):
                    _check_message(status, path)
                else:
                    with _watch_lock:
                        _pending.discard(path)
                    if not path.is_symlink():
                        _check_dispatch(status, path)
            except Exception as error:
                with _watch_lock:
                    if isinstance(error, FileNotFoundError) and not path.exists():
                        _pending.discard(path)
                        continue
                    _pending.add(path)
                status.report_delivery_error(path, error)


class ListSendKind(Enum):
    FEEDBACK = "List feedback needs attention"
    ANSWER = "List answer needs attention"
    GO = "List Go needs attention"
    NEXT_STEP = "next-step"


def send_list(keeper: staff.StaffId, row: str, request: str, recipients: tuple[staff.StaffId, ...], message: str, *,
              key: str, pending_recipients: set[staff.StaffId] | None, confirm: bool = False,
              root: Path, kind: ListSendKind) -> list[change_page.DeliveryFailure]:
    """A retry checks the staff receipt for each held recipient."""
    source = list_records.folder(keeper) / f"{row}.md"
    next_step = kind is ListSendKind.NEXT_STEP
    attempt = request.removesuffix(list_records.GO_NEXT_STEP) if next_step else request
    group = review_delivery_key(source, row, attempt) if next_step else key
    path = root / (LIST_WAIT + hashlib.sha256(group.encode()).hexdigest() + ".json")
    held: HeldListSend
    with _watch_lock:
        try:
            held = cast(HeldListSend, change_page.stored_record(path))
        except FileNotFoundError:
            title = ListSendKind.GO.value if next_step else kind.value
            held = {"keeper": keeper, "row": row, "attempt": attempt, "title": title,
                    "go": kind is not ListSendKind.FEEDBACK, "held_at": time.time(), "waiting": {}, "accepted": {}}
        previous = held["waiting"].get(key, [])
        known = held["accepted"].get(key, [])
    # A Go retry can read the ledger before the watch finishes and removes its file.
    candidates = tuple(target for target in recipients if target not in previous and target not in known)
    targets = tuple(target for target in candidates
                    if kind is ListSendKind.FEEDBACK or not staff.delivery_recorded(target, key))
    failures = change_page.send_once(change_page.SENDER, targets, message, key=key, confirm=confirm,
                                     pending_recipients=pending_recipients) if targets else []
    # A lost reply can already have a receipt. The normal retry retrieves it with the same delivery key.
    waiting = [failure.recipient for failure in failures if isinstance(failure, change_page.UnconfirmedDelivery)
               and failure.held and failure.needs_staff_receipt and isinstance(failure.recipient, str)
               and not staff.delivery_recorded(failure.recipient, key)]
    missed = {failure.recipient for failure in failures}
    if pending_recipients:
        missed.update(pending_recipients)
    accepted = [target for target in candidates if target not in missed]
    if waiting or accepted:
        with _watch_lock:
            if path.exists():
                held = cast(HeldListSend, change_page.stored_record(path))
            elif not waiting:
                return failures
            else:
                held["held_at"] = time.time()
            if waiting:
                held["waiting"].setdefault(key, []).extend(waiting)
            held["accepted"].setdefault(key, []).extend(accepted)
            _save_watch(path, held)
    for target in previous:
        if target in recipients and not staff.delivery_recorded(target, key):
            failures.append(change_page.UnconfirmedDelivery(target, "The sender has not confirmed delivery.",
                                                            needs_staff_receipt=True, held=True))
    return failures


def _check_list(path: Path) -> None:
    with _watch_lock:
        try:
            held = cast(HeldListSend, change_page.stored_record(path))
        except FileNotFoundError:
            _pending.discard(path)
            return
    keeper, row, attempt = held["keeper"], held["row"], held["attempt"]
    source = list_records.folder(keeper) / f"{row}.md"
    go = held["go"]
    try:
        item = list_records.load(keeper, row)
        feedback = the_list.feedback_requests(item)
        request = the_list.go_next_step_request(attempt) if go else attempt
        notice = feedback.get(request)
        notice_open = notice is not None and (notice.state != "sent" or notice.action_words_unconfirmed)
        entry = go_ledger.read(path.parent, attempt) if go else None
        go_open = entry is not None and (not all(entry["sent"].values()) or bool(entry.get("words_unconfirmed")))
    except list_records.ListError:
        if record_store.saved_path_exists(source):
            raise
        _remove(path, held)
        return
    except FileNotFoundError:
        _remove(path, held)
        return
    if notice_open or go_open:
        waiting = sorted({target for key, targets in held["waiting"].items() for target in targets
                          if not staff.delivery_recorded(target, key)})
        if waiting:
            if "receipt_alert" not in held and _late(held["held_at"]):
                _alert_watch(path, held, item.producer, source, _message(held["title"], source, row, waiting))
            return
        with _watch_lock:
            if change_page.stored_record(path) != held:
                return
        confirmed = {target for targets in (*held["waiting"].values(), *held["accepted"].values()) for target in targets}
        if notice_open:
            def finish(current: list_records.ListItem, feedback: list_records.PageFeedback) -> list_records.PageFeedback:
                if current.id == row and confirmed.issuperset(feedback.recipient_ids(keeper)):
                    return replace(feedback, state="sent", alerted_to="", action_words_unconfirmed=False)
                return feedback

            the_list.deliver_feedback(keeper, row, request, finish, retry_words=True)
            latest = the_list.feedback_requests(list_records.load(keeper, row)).get(request)
            if latest is not None and (latest.state != "sent" or latest.action_words_unconfirmed):
                return
        if go_open:
            key = review_delivery_key(source, row, attempt)
            if reached := held["waiting"].get(key):
                go_ledger.mark_sent(path.parent, attempt, reached, set())
    _remove(path, held)


def _remove(path: Path, snapshot: HeldListSend | _HeldMessage) -> None:
    with _watch_lock:
        if change_page.stored_record(path) != snapshot:
            return
        path.unlink(missing_ok=True)
        _pending.discard(path)


def has_pending(status: change_page.DeliveryStatus) -> bool:
    with _watch_lock:
        return not status.receipts_scanned or any(path.parent == status.root for path in _pending)
