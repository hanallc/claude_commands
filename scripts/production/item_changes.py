"""Keep a change and its check on the List item that the change serves."""
from __future__ import annotations

from collections.abc import Callable, Collection
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from functools import cached_property, wraps
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

from scripts.production import change_routing, list_exchange, list_records, list_settings, record_store, staff, unit_lookup
from scripts.production.item_refs import ConflictingCheckpoints, InvalidFastTrackRange, NoWorkListItem, Visible, WorkListItem
from scripts.production.list_records import ListItem, ListReport, ReportKind, ScannedListRow
from scripts.production.new_records import ChangeDetails
from scripts.review_links import image_store


_NO_OWNER = staff.StaffId("")


class _List(Protocol):
    def change_item_records(self) -> dict[str, ScannedListRow]: ...
    def save_item(self, store: record_store.NumberedRecords, item: ListItem) -> None: ...
    def change_task(self, title: str, owner: staff.StaffId, requester: staff.StaffId | list_exchange.Nate,
                    key: Callable[[int], str], attach: Callable[[ListItem], ListItem], preview: int, *,
                    merge: str, check: str, live: bool) -> ScannedListRow: ...


def _api() -> _List:
    return cast(_List, cast(object, import_module("scripts.production.the_list")))


def native(key: str) -> bool:
    return key.startswith("change/") and key.count("/") == 3


def qualified(owner: str, key: str) -> str:
    return key if native(key) else f"{owner}/{key}"


def preview_image(identity: str) -> str:
    """Check a Mockups image without copying it to the change store."""
    if not image_store.IDENTITY.fullmatch(identity):
        return ""
    folder = change_routing.review_root() / image_store.IMAGES_FOLDER / identity
    try:
        name = image_store.read_record(folder)["file"]
        path = folder / name
        if path.name == name and path.suffix in image_store.SUFFIXES and not path.is_symlink() and path.is_file():
            return identity
    except (OSError, ValueError):
        return ""
    return ""


def task(owner: str, key: str) -> str:
    if native(key):
        return "gate:change-" + sha256(key.encode()).hexdigest()
    return f"row:{owner}-{key}"


def _row(item: ListItem, report: ListReport, details: ChangeDetails) -> dict[str, str]:
    merged = details["live"]
    if details["merge"]:
        merged += " · " + details["merge"][:8]
    return {"#": report.evidence_key, "Item": item.id, "Change": report.words, "Merged": merged,
            "How to check": details["check"], "Image": details["image"], "Production": details["production"],
            "Producer": details["producer"], "Urgency": details["urgency"], "Add request": details["request"],
            "On the Mac build": "not yet", "Kind": ""}


class Index:
    """Read the List once. Include each write in the remaining work of the same command."""

    def __init__(self) -> None:
        self.items: dict[str, ScannedListRow] = _api().change_item_records()
        self.entries: dict[str, dict[str, dict[str, str]]] = {}
        self.requests: dict[str, str] = {}
        self.proving: dict[str, dict[str, str]] = {}
        self.preview: int = 1
        for saved in self.items.values():
            self.update(saved)

    def update(self, saved: ScannedListRow) -> None:
        item = saved.item
        self.items[item.id] = saved
        for report in list_records.item_reports(item):
            key = report.evidence_key
            if report.kind != ReportKind.CHANGE or not native(key) or key not in item.record_details:
                continue
            details = cast(ChangeDetails, item.record_details[key])
            self.entries.setdefault(details["listing"], {})[key] = _row(item, report, details)
            if _proving(item, details["merge"], key):
                self.proving.setdefault(details["merge"], {})[item.id] = key
            if details["request"]:
                self.requests[details["request"]] = key


class _Request:
    @cached_property
    def moved(self) -> bool:
        return list_settings.is_moved(list_settings.Family.CHANGES)

    @cached_property
    def entries(self) -> Index:
        return Index()


_current = ContextVar[_Request | None]("change_request", default=None)


def session[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    @wraps(function)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        if _current.get() is not None:
            return function(*args, **kwargs)
        token = _current.set(_Request())
        try:
            return function(*args, **kwargs)
        finally:
            _current.reset(token)
    return run


def moved() -> bool:
    return (_current.get() or _Request()).moved


def index() -> Index:
    return (_current.get() or _Request()).entries


def drop_index() -> None:
    """Discard the facts that the command read before it took the write lock."""
    request = _current.get()
    if request is not None and "entries" in vars(request):
        del vars(request)["entries"]


def last_key(identity: str) -> str:
    saved = index().items.get(identity)
    if saved is not None:
        for report in reversed(list_records.item_reports(saved.item)):
            if native(report.evidence_key) and report.evidence_key in saved.item.record_details:
                return report.evidence_key
    return ""


def paths(folder: Path) -> list[Path]:
    return [folder / name for name in index().entries] if moved() else []


def path_for(folder: Path, key: str) -> Path | None:
    if native(key) and moved():
        return next((folder / name for name, entries in index().entries.items() if key in entries), None)
    return None


def rows(path: Path) -> list[dict[str, str]]:
    return [dict(row) for row in index().entries.get(path.name, {}).values()] if moved() else []


def selection(binding: Visible, explicit: WorkListItem | NoWorkListItem, items: Collection[str],
              key: str, warnings: list[str]) -> WorkListItem | NoWorkListItem:
    if isinstance(explicit, WorkListItem) and explicit.identity not in items:
        warnings.append(f"change review: {key}: item cell {explicit.identity} names no List item.")
        explicit = NoWorkListItem.UNNAMED
    if isinstance(explicit, WorkListItem):
        return explicit
    for fallback in binding.fallback_items:
        if isinstance(fallback, ConflictingCheckpoints):
            warnings.append(f"change review: {key}: checkpoints {fallback.first[:8]} and "
                            + f"{fallback.second[:8]} both carry the commit. No phase item.")
        elif fallback.identity in items:
            return fallback
        elif fallback != binding.work_item:
            warnings.append(f"change review: {key}: work item {fallback.identity} names no List item.")
    return explicit


def owner_for(router: change_routing.StaffRouting, row: dict[str, str], path: Path, production: Path,
              record: staff.StaffSnapshot) -> staff.StaffId:
    routed = router.owner(row, path)
    if isinstance(routed, change_routing.StaffRoutedChange):
        return routed.unit_id
    if isinstance(routed, change_routing.ShowrunnerOwnChange) and isinstance(routed.showrunner_id, str):
        return routed.showrunner_id
    return unit_lookup.doc_owner(production, record).id


def warn_reason(binding: Visible, key: str, identity: str, warnings: list[str]) -> None:
    if reason := binding.reason_items:
        detail = (f"has invalid range {reason.text}" if isinstance(reason, InvalidFastTrackRange)
                  else "names " + ", ".join(reason))
        warnings.append(f"change review: {key}: the fast-track reason {detail}. "
                        + f"Use change_review.py move-item --row {key} --from {identity} --item L<number>.")


def _proving(item: ListItem, merge: str, key: str) -> bool:
    return (item.item_type is list_records.ItemType.TASK
            and list_records.shown_step(item) is list_records.WorkStep.PROVING
            and any(isinstance(entry.what, list_records.StepStarted) and entry.source == "change review"
                    and entry.what.event_id == f"change:{merge}:{key}" and entry.what.working_count == item.working_count
                    for entry in item.log))


def on_main(merge: str, moment: datetime, *, preview: bool) -> None:
    """Deliver only the Tasks that this merge started at Proving."""
    def deliver(item: ListItem) -> ListItem:
        if key not in item.record_details or not _proving(item, merge, key):
            return item
        details = cast(ChangeDetails, item.record_details[key])
        check = " ".join(details["check"].split())
        state, eta = list_records.ItemState.DELIVERED, list_records.EtaStatus.DELIVERED
        change = list_records.FieldChange("Updated", {"state": state, "eta": eta, "next_step": check})
        log = (*item.log, list_records.ItemChange(moment, change, "change review"))
        return replace(item, state=state, eta=eta, next_step=check, updated=moment, log=log)

    for identity, key in index().proving.get(merge, {}).items():
        if list_settings.read_model(list_records.folder(index().items[identity].keeper)) is list_settings.Model.NEW:
            _edit(identity, deliver, preview)


def _attach(item: ListItem, key: str, words: str, details: ChangeDetails) -> ListItem:
    report = ListReport(ReportKind.CHANGE, key, words)
    return replace(list_records.with_report(item, report), record_details={**item.record_details, key: details},
                   reviews=tuple(dict.fromkeys((*item.reviews, key))))


def _edit(identity: str, edit: Callable[[ListItem], ListItem], preview: bool) -> None:
    saved = index().items[identity]
    store = list_records.item_store(saved.keeper)
    with nullcontext() if preview else store.locked():
        before = saved.item if preview else list_records.load(saved.keeper, identity)
        item = edit(before)
        if not preview and item is not before:
            _api().save_item(store, item)
        index().update(replace(saved, item=item))


@session
def save(path: Path, identity: str, words: str, details: ChangeDetails, preview: bool, *,
         key: str = "", owner: staff.StaffId = _NO_OWNER, live: bool = True,
         requester: staff.StaffId | list_exchange.Nate = list_exchange.Nate.USER) -> dict[str, str]:
    if identity and not key and details["merge"]:
        item = index().items[identity].item
        for report in list_records.item_reports(item):
            prior_key = report.evidence_key
            if report.words == words and native(prior_key) and prior_key in item.record_details:
                prior = cast(ChangeDetails, item.record_details[prior_key])
                if prior["merge"] == details["merge"] and prior["check"] == details["check"]:
                    return index().entries[prior["listing"]][prior_key]
    if not details["merge"] and not details["request"]:
        details["request"] = uuid4().hex
    suffix = (details["merge"] or details["request"])[:8]

    def make(number: int) -> str:
        return f"change/{owner}/L{number}/{suffix}"

    def attach(item: ListItem) -> ListItem:
        nonlocal key
        if not key:
            who = item.producer if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
            base = f"change/{who}/{item.id}/{suffix}"
            key = base
            count = 1
            while key in item.record_details:
                count += 1
                key = f"{base}-{count}"
        if (identity and item.item_type is list_records.NoItemType.ABSENT and not list_records.item_reports(item)
                and list_settings.read_model(list_records.folder(index().items[identity].keeper)) is list_settings.Model.NEW):
            item = replace(item, item_type=list_records.item_type(item))
        return _attach(item, key, words, details)

    if identity:
        _edit(identity, attach, preview)
    else:
        saved = _api().change_task(" ".join(words.split()), owner, requester, make, attach,
                                   index().preview if preview else 0, merge=details["merge"],
                                   check=" ".join(details["check"].split()), live=live)
        index().update(saved)
        if preview:
            index().preview = saved.item.number + 1
    return index().entries[path.name][key]


def _publish(path: Path, item: Visible, production: Path, record: staff.StaffSnapshot,
            requester: staff.StaffId | list_exchange.Nate | None, details: ChangeDetails,
            preview: bool, warn: Callable[[str], None], *, live: bool) -> dict[str, str]:
    warnings: list[str] = []
    label = details["merge"] or details["request"] or item.change
    work = selection(item, item.work_item, index().items, label, warnings)
    if isinstance(work, WorkListItem):
        row = save(path, work.identity, item.change, details, preview)
    else:
        router = change_routing.StaffRouting(record, {}, sources=[])
        cells = {"Producer": details["producer"], "Production": details["production"], "Change": item.change}
        owner = owner_for(router, cells, path, production, record)
        row = save(path, "", item.change, details, preview, owner=owner, requester=requester or owner, live=live)
        warn_reason(item, row["#"], row["Item"], warnings)
    for warning in warnings:
        warn(warning)
    return row


def enrich(path: Path, row: dict[str, str], item: Visible, image: str, preview: bool) -> dict[str, str]:
    key = row["#"]
    details = cast(ChangeDetails, index().items[row["Item"]].item.record_details[key]).copy()
    details.update(check=item.how(), image=image)
    return save(path, row["Item"], item.change, details, preview, key=key)


def _remove(item: ListItem, key: str) -> ListItem:
    reports = [report for report in list_records.item_reports(item) if report.evidence_key != key]
    details = item.record_details.copy()
    del details[key]
    return replace(item, report=reports[0] if reports else list_records.NoListReport.ABSENT,
                   later_reports=tuple(reports[1:]), record_details=details,
                   reviews=tuple(link for link in item.reviews if link != key))


def take_back(merge: str) -> list[str]:
    removed: list[str] = []
    with record_store.list_destination_lock():
        drop_index()
        for entries in index().entries.values():
            for key, row in list(entries.items()):
                identity = row["Item"]
                details = cast(ChangeDetails, index().items[identity].item.record_details[key])
                saved = details["merge"]
                if details["from_record"] and (saved.startswith(merge) or merge.startswith(saved)):
                    _edit(identity, lambda item: _remove(item, key), False)
                    del entries[key]
                    _ = index().requests.pop(details["request"], None)
                    removed.append(key)
    return removed


def publish_rows(path: Path, production: Path, record: staff.StaffSnapshot, items: list[Visible],
                 images: dict[int, str], identities: list[str], producers: list[str], merge: str,
                 live: str, request: str, urgency: str, requester: staff.StaffId | list_exchange.Nate | None,
                 preview: bool, warn: Callable[[str], None], *, before_push: bool) -> list[dict[str, str]]:
    saved: list[dict[str, str]] = []
    for position, image in images.items():
        item = items[position]
        details: ChangeDetails = {
            "live": live, "merge": merge, "check": item.how(), "image": image,
            "production": identities[position], "producer": producers[position], "from_record": item.from_record,
            "listing": path.name, "request": request, "urgency": urgency,
        }
        saved.append(_publish(path, item, production, record, requester, details, preview, warn, live=not before_push))
    return saved
