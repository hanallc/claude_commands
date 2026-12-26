"""Check the receipts of saved messages and the saves that stay open."""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import NotRequired, TypedDict, cast
from urllib.parse import parse_qs, parse_qsl, urlsplit

from scripts.lib import atomic_file, conf, user_zone
from scripts.message import send
from scripts.production import change_review, duty_alert, list_destination, list_records, producer_map, record_store, staff
from scripts.review_links import change_page, new_item_dialog, review_submissions, save_log, send_hold
from scripts.review_links.change_page import send_to_staff as send_to_staff
from scripts.review_links.review_keys import review_delivery_key
from scripts.review_links.send_hold import AlertRoute as AlertRoute

MESSAGE_WAIT = ".review-link-message-receipt-"
NEW_ITEM_PATHS = frozenset((new_item_dialog.NEW_ITEM_PATH, new_item_dialog.STUDIO_NEW_ITEM_PATH))
_pending: set[Path] = set()
_watch_lock = threading.RLock()
_checks = threading.Lock()


def _late(start: float, *, failed: bool = False) -> bool:
    settings = conf.read_or_repository("review_links", missing_keys_from_repository=True)
    minutes = settings.whole("save.failed_alert_minutes") if failed else settings.whole("save.receipt_alert_minutes")
    return time.time() - start >= 60 * minutes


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
    """Send the alert. A FinalSendFailure tells the caller to store the next route."""
    target = staff.snapshot().by_id(staff.StaffId(route["recipient"]))
    if target is None or target.name.casefold() == "nate" or target.id.casefold() == "nate":
        raise change_page.FinalSendFailure(f"The alert recipient {route['recipient']} has no staff row for alerts.")
    result = send_to_staff(target.id, change_page.SENDER, text, key=route["key"], purpose="alert")
    return isinstance(result, change_page.DeliveryConfirmed)


def _sender_states() -> send.KeyStates:
    """Read the record of the sender. A record that cannot be read proves no alert."""
    try:
        return send.read_key_states(require_readable=True)
    except (OSError, ValueError):
        return {}


def _sender_alerted(states: send.KeyStates, key: str, person: staff.StaffId, session: str) -> bool:
    """Report if a session got the alert of the sender. An alert that waits, or that has no send time, does not count."""
    notices = states.get(key, {"last": {}}).get("review_notices", {})
    for slot in (person, f"staff:{person}", f"session:{session}"):
        alert = f"kept-handoff:{notices.get(slot, '')}"
        state = states.get(alert, {"last": {}})
        if (send.accepted_in_state(states, alert) and state["last"] and not state.get("pending")
                and all(send.accepted_wait(state, address, stamp) is None for address, stamp in state["last"].items())):
            return True
    return False


def _without_sender_alert(states: send.KeyStates, key: str, recipients: list[staff.StaffId]) -> list[staff.StaffId]:
    """Leave out each recipient whose delivery already gave an alert."""
    members = staff.snapshot()
    sessions = {row.id: str(row.current_session) for person in recipients if (row := members.by_id(person))}
    try:
        return [person for person in recipients
                if not _sender_alerted(states, key, person, sessions.get(person, ""))]
    except (OSError, ValueError):
        return recipients


def _next_route(failed: AlertRoute) -> AlertRoute | None:
    """The duty holder gets an alert that its first recipient can never get. With no other recipient, wait for the next limit."""
    try:
        holder = _route(producer_map.NO_ROW, failed["key"])
    except conf.Unusable:
        return None
    return None if holder is None or holder["recipient"] == failed["recipient"] else holder


def _message(title: str, source: Path, row: str, recipients: list[staff.StaffId], *, change: bool = False) -> str:
    where = "with the change" if change else "in the item"
    return "\n".join((title, f"List: {source}", f"Row: {row}", f"Recipient: {', '.join(recipients)}",
                      "Last error: The sender has not confirmed delivery.",
                      f"The user's answer is saved {where}. Read it there. No second message goes out."))


@dataclass(frozen=True)
class _OpenSave:
    owner: _AlertOwner
    source: Path
    row: str
    purpose: str
    text: str


def _open_save(saved: send_hold.PendingFile) -> _OpenSave:
    """Name the item and its producer. A save with no List item goes to the unrouted alert duty."""
    path, body = urlsplit(saved["path"]).path, base64.b64decode(saved["body"])
    fields = dict(parse_qsl(body.decode(errors="replace"), keep_blank_values=True))
    target = save_log.target(path, body)
    owner: _AlertOwner = producer_map.NO_ROW
    source, row = Path(path), target.item
    number = (fields.get("id") or fields.get("studio_item", "")).rpartition("/")[2]
    if re.fullmatch(r"L[0-9]+", number):
        keeper = fields.get("keeper", "")
        if not keeper and (found := record_store.list_keeper(conf.read_or_repository("console"), staff.snapshot())):
            keeper = found.id
        if keeper:
            source, row = list_records.folder(staff.StaffId(keeper)) / f"{number}.md", number
            try:
                owner = _item_owner(staff.StaffId(keeper), number)
            except (_MissingItem, list_records.ListError):
                # The save can never finish without its item. A person must still get the alert.
                pass
    if fields.get("action") == "approve-plan":
        return _OpenSave(owner, source, row, "approval", "\n".join((
            "An approval needs attention", f"List: {source}", f"Row: {row}",
            "Last error: The approval has not finished.", "The press is saved. The server repeats it.")))
    return _OpenSave(owner, source, row, "save", "\n".join((
        "A save needs attention", f"Page: {path}", f"Action: {target.action}", f"Item: {row or 'none'}",
        "Last error: The save has not finished.", "The save is stored. The server repeats it.")))


def _failed_save(late: _OpenSave, first: send_hold.FirstSave) -> _OpenSave:
    """Name the item, the button and the later saves that wait."""
    path, body = urlsplit(first.saved["path"]).path, base64.b64decode(first.saved["body"])
    item = late.row or "none"
    if late.source.parent.name == "list":
        try:
            item = f"{late.row} {list_records.load(staff.StaffId(late.source.parent.parent.name), late.row).title}"
        except (OSError, ValueError, list_records.ListError):
            pass
    button = "Send" if path in NEW_ITEM_PATHS else ""
    if not button:
        read = cast(Callable[[str, Mapping[str, list[str]]], str],
                    import_module("scripts.review_links.unapplied_saves").button_name)
        try:
            button = read(path, parse_qs(body.decode(errors="replace"), keep_blank_values=True))
        except (OSError, ValueError, KeyError):
            pass
    return replace(late, text="\n".join((
        "The server could not apply a save", f"Page: {path}", f"Item: {item}",
        f"Button: {button or save_log.target(path, body).action}", f"Later saves that wait behind it: {first.waiting}",
        "The save is stored. The server repeats it.")))


def _give_alert(alert: send_hold.StoredAlert, owner: _AlertOwner, key: str, text: str,
                keep: Callable[[send_hold.StoredAlert], bool]) -> None:
    """Send one alert. Keep its route before the first try, so that each try has the same key and recipient."""
    route = alert.get("route")
    if route is None:
        route = _route(owner, key)
        if route is None:
            return
        alert["route"] = route
        if not keep(alert):
            return
    try:
        if _notify(route, text):
            alert["sent"] = route["key"]
            _ = keep(alert)
    except change_page.FinalSendFailure:
        following = _next_route(route)
        _ = keep(send_hold.StoredAlert(since=alert["since"], route=following) if following
                 else send_hold.StoredAlert(since=time.time()))
        raise


def _check_damaged(holds: send_hold.Holds) -> None:
    """Give one alert for each stored press that the server cannot read. The save log names its item."""
    damaged = holds.damaged_files()
    records: dict[str, save_log.LastRecord] = {}
    for path, alert in damaged.items():
        try:
            if not _late(alert["since"]) or not holds.still_damaged(path):
                continue
            # The first late file reads the log for all files of this pass.
            records = records or save_log.last_records(holds.root, (file.stem for file in damaged))
            last = records[path.stem]
            owner: _AlertOwner = producer_map.NO_ROW
            try:
                owner, _ = _linked_owner(last.target.item.rpartition("/")[2], producer_map.NO_ROW)
            except (_MissingItem, list_records.ListError):
                # A person must still get the alert.
                pass
            written = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            text = "\n".join((
                "The server cannot read a stored press", f"Item: {last.target.item or 'none'}",
                f"Action: {last.target.action or 'unknown'}", f"Last record in the save log: {last.state}",
                f"File time: {user_zone.shown_time(written, labeled=True)}", f"File: {path}",
                "Last error: The file of the press is damaged.",
                "Read the words in the file. If the item does not have this press, apply it for nate.",
                "The browser of nate can send the press again.",
                "Do not apply it if the last record is applied, confirmed, refused, undone or kept by rule 3."))
            _give_alert(alert, owner, review_delivery_key(path, "", path.stem, purpose="damaged"), text,
                        functools.partial(holds.update_damage_alert, path))
        except Exception as error:
            print(f"review-links damaged send hold {path.name}: {error}", file=sys.stderr)


def _check_pictures(holds: send_hold.Holds, missing_copy: send_hold.MissingPageCopy | None) -> None:
    """Give one alert for each applied save that still waits for a picture."""
    find_owner = cast(Callable[[Path, send_hold.PictureDestination], tuple[_AlertOwner, str]],
                      import_module("scripts.review_links.picture_saves").alert_owner)
    for key, since in holds.picture_waits().items():
        try:
            if not _late(since):
                continue
            batch = holds.waiting_pictures(key, missing_copy)
            if batch is None or "sent" in batch.get("alert", {}):
                continue
            owner, item = find_owner(holds.root, batch["target"])
            text = "\n".join((
                "A picture of a save did not arrive", f"Item: {item}",
                f"Pictures that arrived: {len(batch['results'])} of {batch['count']}",
                "Last error: The browser has not sent each picture.", "The words are saved."))
            _give_alert(batch.get("alert", send_hold.StoredAlert(since=since)), owner,
                        review_delivery_key(holds.root, "", key, purpose="picture"), text,
                        functools.partial(holds.update_picture_alert, key))
        except Exception as error:
            print(f"review-links pictures of send hold {key}: {error}", file=sys.stderr)


def check_saves(holds: send_hold.Holds, *, stopped: bool, missing_copy: send_hold.MissingPageCopy | None = None) -> None:
    """Give one alert for the oldest open save of each order group.

    Each applied save without its pictures and each stored press that the server cannot read also gives one alert.

    The time limits start again when a List stop ends.
    """
    with _checks:
        if stopped:
            holds.list_stopped = True
            return
        if holds.list_stopped:
            for key, saved in holds.open_saves().items():
                saved["approval_since"] = time.time()
                try:
                    _ = holds.update_approval(key, saved)
                except OSError as error:
                    print(f"review-links open save {key}: {error}", file=sys.stderr)
            for key in holds.picture_waits():
                try:
                    _ = holds.update_picture_alert(key, send_hold.StoredAlert(since=time.time()))
                except OSError as error:
                    print(f"review-links pictures of send hold {key}: {error}", file=sys.stderr)
            for path in holds.damaged_files():
                try:
                    _ = holds.update_damage_alert(path, send_hold.StoredAlert(since=time.time()))
                except OSError as error:
                    print(f"review-links damaged send hold {path.name}: {error}", file=sys.stderr)
            holds.list_stopped = False
        _check_damaged(holds)
        _check_pictures(holds, missing_copy)
        for key, first in holds.first_saves().items():
            saved, failed_since = first.saved, first.failed_since
            try:
                if "approval_alert" in saved:
                    continue
                if saved.get("failed_since") != failed_since:
                    if failed_since is None:
                        del saved["failed_since"]
                    else:
                        saved["failed_since"] = failed_since
                    if not holds.update_approval(key, saved):
                        continue
                failed = failed_since is not None and _late(
                    max(failed_since, saved.get("approval_since", 0.0)), failed=True)
                if not (failed or _late(first.start)) or _has_first_message(saved):
                    continue
                late = _open_save(saved)
                if failed:
                    late = _failed_save(late, first)
                route = saved.get("approval_route")
                if route is None:
                    route = _route(late.owner, review_delivery_key(late.source, late.row, key, purpose=late.purpose))
                    if route is None:
                        continue
                    saved["approval_route"] = route
                if not holds.update_approval(key, saved):
                    continue
                try:
                    if not _notify(route, late.text):
                        continue
                    saved["approval_alert"] = route["key"]
                except change_page.FinalSendFailure:
                    if following := _next_route(route):
                        saved["approval_route"] = following
                    else:
                        del saved["approval_route"]
                        saved["approval_since"] = time.time()
                    raise
                finally:
                    _ = holds.update_approval(key, saved)
            except Exception as error:
                print(f"review-links open save {key}: {error}", file=sys.stderr)


def _has_first_message(saved: send_hold.PendingFile) -> bool:
    """A failed first message starts its own alert in the marker, so the save gives none."""
    if urlsplit(saved["path"]).path not in NEW_ITEM_PATHS:
        return False
    try:
        fields = cast(object, json.loads(base64.b64decode(saved["body"])))
        request = cast(dict[str, object], fields).get("request_id") if isinstance(fields, dict) else None
        marker = cast(_FirstMessage, change_page.stored_record(review_submissions.first_message_marker(str(request))))
        return "held_at" in marker
    except (OSError, ValueError, review_submissions.SubmissionError):
        return False


class _FirstMessage(TypedDict):
    """The alert fields that the marker of a New item keeps until its first message has a claim."""

    request_id: str
    held_at: NotRequired[float]
    alert_route: NotRequired[AlertRoute]
    receipt_alert: NotRequired[str]


def check_first_message(status: change_page.DeliveryStatus, path: Path, owner: staff.StaffId) -> None:
    """Give one alert when the server cannot prepare the first message of a New item."""
    def change(edit: Callable[[_FirstMessage], None]) -> _FirstMessage | None:
        # A claim removes the marker under this lock.
        with status.locked():
            try:
                fields = cast(_FirstMessage, change_page.stored_record(path))
            except FileNotFoundError:
                return None
            before = json.dumps(fields)
            edit(fields)
            if json.dumps(fields) != before:
                atomic_file.write_text_atomic(path, json.dumps(fields), new_file_mode=0o600)
            return fields

    def start(fields: _FirstMessage) -> None:
        since = fields.setdefault("held_at", time.time())
        if "receipt_alert" not in fields and "alert_route" not in fields and _late(since):
            route = _route(owner, review_delivery_key(path, fields["request_id"], "first-message", purpose="receipt"))
            if route is not None:
                fields["alert_route"] = route

    saved = change(start)
    route = None if saved is None or "receipt_alert" in saved else saved.get("alert_route")
    if saved is None or route is None:
        return
    text = "\n".join(("A New item message needs attention", f"Request: {saved['request_id']}", f"File: {path}",
                      "Last error: The server cannot prepare the first message.",
                      "The item is saved. The server repeats the message."))
    try:
        if _notify(route, text):
            _ = change(lambda fields: fields.update(receipt_alert=route["key"]))
    except change_page.FinalSendFailure:
        _ = change(lambda fields: _change_route(fields, route))
        raise


def _change_route(fields: _FirstMessage | _HeldMessage | change_page.StoredReviewDispatch,
                  failed: AlertRoute) -> None:
    if fields.get("alert_route") != failed:
        return
    if following := _next_route(failed):
        fields["alert_route"] = following
    else:
        _ = fields.pop("alert_route")
        fields["held_at"] = time.time()


class _MissingItem(Exception):
    """The List no longer has the item that owns the message."""


def _item_owner(keeper: staff.StaffId, row: str) -> staff.StaffId:
    try:
        return list_records.load(keeper, row).producer
    except list_records.ListError as error:
        if record_store.saved_path_exists(list_records.folder(keeper) / f"{row}.md"):
            raise
        raise _MissingItem(row) from error


def _linked_owner(item: str, fallback: _AlertOwner) -> tuple[_AlertOwner, bool]:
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


def _save_watch(path: Path, held: _HeldMessage) -> None:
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


def _check_message(status: change_page.DeliveryStatus, path: Path, sender: Callable[[], send.KeyStates]) -> None:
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
    route = held.get("alert_route") or _route(owner, review_delivery_key(source, row, attempt, purpose="receipt"))
    if route is None:
        return
    with _watch_lock:
        if change_page.stored_record(path) != held:
            return
        if "alert_route" not in held:
            held["alert_route"] = route
            _save_watch(path, held)
    # With no silent recipient, the file keeps only the mark.
    silent = _without_sender_alert(sender(), key, waiting)
    failure: change_page.FinalSendFailure | None = None
    try:
        if silent and not _notify(route, _message("Change review delivery needs attention", source, row, silent, change=change)):
            return
    except change_page.FinalSendFailure as error:
        failure = error
    with _watch_lock:
        current = cast(_HeldMessage, change_page.stored_record(path))
        if current.get("alert_route") == route:
            if failure is None:
                current["receipt_alert"] = route["key"]
            else:
                _change_route(current, route)
            _save_watch(path, current)
    if failure is not None:
        raise failure


def _check_dispatch(status: change_page.DeliveryStatus, path: Path, sender: Callable[[], send.KeyStates]) -> None:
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
    silent = _without_sender_alert(sender(), key, waiting)
    failure: change_page.FinalSendFailure | None = None
    try:
        if silent and not _notify(route, _message("Change review delivery needs attention", source, row, silent, change=change)):
            return
    except change_page.FinalSendFailure as error:
        failure = error
    with status.locked():
        fields = status.closeout_fields(page, row)
        current = fields.get("review_dispatch")
        if current is not None and current["attempt"] == attempt:
            if failure is None:
                current["receipt_alert"] = route["key"]
            else:
                _change_route(current, route)
            status.write_closeout(path, fields)
    if failure is not None:
        raise failure


def _add_watch_files(status: change_page.DeliveryStatus) -> None:
    """Add the files that another process wrote, such as a review command. A failed read must not end the server."""
    try:
        with os.scandir(status.root) as entries:
            _pending.update(status.root / entry.name for entry in entries
                            if entry.name.startswith(MESSAGE_WAIT) and entry.name.endswith(".json"))
    except FileNotFoundError:
        pass
    except OSError as error:
        status.report_delivery_error(status.root, error)


def check_messages(status: change_page.DeliveryStatus) -> None:
    """Read the result files once and the watch files at each pass."""
    with _checks:
        with _watch_lock:
            if not status.receipts_scanned:
                _pending.update(status.root.glob(change_page.CLOSEOUT_PREFIX + "*.json"))
                status.receipts_scanned = True
            _add_watch_files(status)
            paths = [path for path in _pending if path.parent == status.root]
        # The sender record is large. Read it only for an alert, and one time in each pass.
        sender = functools.cache(_sender_states)
        for path in paths:
            try:
                if path.name.startswith(MESSAGE_WAIT):
                    _check_message(status, path, sender)
                else:
                    with _watch_lock:
                        _pending.discard(path)
                    if not path.is_symlink():
                        _check_dispatch(status, path, sender)
            except Exception as error:
                with _watch_lock:
                    if isinstance(error, FileNotFoundError) and not path.exists():
                        _pending.discard(path)
                        continue
                    _pending.add(path)
                status.report_delivery_error(path, error)


def _remove(path: Path, snapshot: _HeldMessage) -> None:
    with _watch_lock:
        if change_page.stored_record(path) != snapshot:
            return
        path.unlink(missing_ok=True)
        _pending.discard(path)


def has_pending(status: change_page.DeliveryStatus) -> bool:
    with _watch_lock:
        _add_watch_files(status)
        return not status.receipts_scanned or any(path.parent == status.root for path in _pending)
