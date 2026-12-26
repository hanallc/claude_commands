"""Keep a change and its check on the List item that the change serves."""
from __future__ import annotations

from collections.abc import Callable, Collection, Generator, Iterable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from functools import cached_property, wraps
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

from scripts.production import change_routing, list_exchange, list_records, list_settings, record_store, staff, unit_lookup
from scripts.production.item_refs import ConflictingCheckpoints, InvalidFastTrackRange, NoWorkListItem, Visible, WorkListItem
from scripts.production.list_records import ListItem, ListReport, ReportKind, ScannedListRow
from scripts.production.new_records import ChangeDetails, ChangeValidation
from scripts.review_links import image_store, question_record, review_events


_NO_OWNER = staff.StaffId("")


class _List(Protocol):
    def change_holder(self, rows: Collection[ScannedListRow], key: str) -> ScannedListRow: ...
    def change_item_records(self) -> dict[str, ScannedListRow]: ...
    def change_items_holding(self, keys: frozenset[str]) -> dict[str, ScannedListRow]: ...
    def save_item(self, store: record_store.NumberedRecords, item: ListItem) -> None: ...
    def change_backfill_item_text(self, item: ListItem) -> str: ...
    def moved_log_lines(self, entries: Collection[list_records.ItemChange]) -> str: ...
    def save_change_text(self, store: record_store.NumberedRecords, item: ListItem, text: record_store.RecordText) -> None: ...
    def change_task(self, title: str, owner: staff.StaffId, requester: staff.StaffId | list_exchange.Nate,
                    key: Callable[[int], str], attach: Callable[[ListItem], ListItem], preview: int, *,
                    merge: str, check: str, live: bool) -> ScannedListRow: ...


def _api() -> _List:
    return cast(_List, cast(object, import_module("scripts.production.the_list")))


class _ReviewErrors(Protocol):
    LIST_VERDICT_MARK: str
    RowNotListed: type[Exception]
    ChangeReviewError: type[Exception]


def _errors() -> _ReviewErrors:
    return cast(_ReviewErrors, cast(object, import_module("scripts.production.change_review")))


class ChangeMapping(Protocol):
    def exchanges(self, key: str, path: Path, row: dict[str, str], slots: dict[str, object],
                  events: tuple[review_events.ReviewLog, ...], item: ListItem,
                  members: staff.StaffSnapshot) -> tuple[list_exchange.FiledExchange, ...]: ...
    def conversation(self, item: ListItem, pairs: tuple[list_exchange.FiledExchange, ...]) -> ListItem: ...
    def event(self, key: str, event: review_events.ReviewLog) -> list_records.ItemChange: ...
    def details(self, path: Path, row: dict[str, str], slots: dict[str, object]) -> ChangeDetails: ...


def mapping() -> ChangeMapping:
    return cast(ChangeMapping, cast(object, import_module("scripts.production.change_move")))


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


def _receipt(item: ListItem, position: int) -> str:
    if position:
        previous = item.log[position - 1]
        request = previous.what
        if (isinstance(request, list_records.PageRequest) and request.request.startswith("change-verdict:")
                and previous.time == item.log[position].time):
            return request.request.removeprefix("change-verdict:")
    return ""


def _events(item: ListItem) -> dict[str, dict[int, review_events.ReviewLog]]:
    """Index each change by its original log positions. Prefer a keyed event for the same attempt."""
    result: dict[str, dict[int, review_events.ReviewLog]] = {}
    attempts: dict[tuple[str, str], int] = {}
    mark = _errors().LIST_VERDICT_MARK
    for position, entry in enumerate(item.log):
        extra = dict(entry.extra_keys)
        what = entry.what
        if isinstance(what, list_records.ChangeVerdict):
            key = what.evidence_key
            attempt = _receipt(item, position) or "item-" + entry.time.isoformat()
            event = review_events.ReviewLog(entry.time, "nate", what.words, mark + attempt, explicit_fault=True)
        elif isinstance(name := extra.get("change"), str):
            key = name
            event = review_events.ReviewLog(entry.time, entry.source, str(extra.get("words", what)),
                                            str(extra.get("request", "")))
        else:
            continue
        events = result.setdefault(key, {})
        if event.feedback_request_id.startswith(mark):
            identity = key, event.feedback_request_id
            prior = attempts.get(identity)
            if prior is not None:
                if isinstance(what, list_records.ChangeVerdict):
                    continue
                del events[prior]
            attempts[identity] = position
        events[position] = event
    return result


def item_rows(item: ListItem) -> Iterator[tuple[str, dict[str, str]]]:
    if not item.record_details:
        return
    events = _events(item)
    for report in list_records.item_reports(item):
        key = report.evidence_key
        if report.kind is ReportKind.CHANGE and key in item.record_details:
            yield key, _row(item, report, cast(ChangeDetails, item.record_details[key]), events.get(key, {}))


def cells(item: ListItem, key: str) -> dict[str, str]:
    """Read one change without using the verdict of another report on the item."""
    report = next((r for r in list_records.item_reports(item) if r.kind is ReportKind.CHANGE and r.evidence_key == key), None)
    if report is None or key not in item.record_details:
        return {}
    return _row(item, report, cast(ChangeDetails, item.record_details[key]), _events(item).get(key, {}))


def _row(item: ListItem, report: ListReport, details: ChangeDetails,
         positions: dict[int, review_events.ReviewLog]) -> dict[str, str]:
    key = report.evidence_key
    merged = details.get("merged", details["live"] + (" · " + details["merge"][:8] if details["merge"] else ""))
    events = tuple(positions.values())
    row = {"#": key if native(key) else key.partition("/")[2], "Change": report.words, "Merged": merged, "Item": item.id if key in item.reviews else "",
            "How to check": details["check"], "Image": details["image"], "Production": details["production"],
            "Producer": details.get("routing_producer", details["producer"]), "Urgency": details["urgency"], "Add request": details["request"],
            "On the Mac build": details.get("mac_build", "not yet"), "Kind": details.get("kind", ""),
            "Review log": review_events.encode(events) if events else "",
            "Saved blank fields": details.get("saved_blank_fields", "")}
    if verdict := details.get("verdict"):
        row.update(Verdict=verdict["words"], Date=verdict["date"])
    return row


def _waiting_prompts(item: ListItem) -> Iterator[tuple[str, ChangeDetails, list_exchange.Message]]:
    changes = {report.evidence_key for report in list_records.item_reports(item) if report.kind is ReportKind.CHANGE}
    for message in item.conversation.waiting() if item.conversation else ():
        key = message.id.rpartition("/")[0]
        if message.source_slot and key in changes and key in item.record_details:
            yield key, cast(ChangeDetails, item.record_details[key]), message


def waiting_questions(item: ListItem) -> Iterator[tuple[str, list_exchange.Message]]:
    """Read each question of nate that waits on a change. Feedback and a change with a verdict do not wait.

    The state of the item does not count: a question on a change of a Closed item also waits.
    """
    for key, details, message in _waiting_prompts(item):
        if not (details.get("withdrawn") or details.get("verdict") or message.source_slot in details.get("feedback_ids", [])):
            yield key, message


def ended_questions(item: ListItem) -> frozenset[str]:
    """Name each question without a reply on a change that has a verdict."""
    return frozenset(message.id for _, details, message in _waiting_prompts(item)
                     if details.get("withdrawn") or details.get("verdict"))


def open_questions(item: ListItem) -> Iterator[tuple[str, question_record.Question]]:
    """Read each waiting question as the reminder job takes it. A question with no saved time has an empty time."""
    for key, message in waiting_questions(item):
        asked = message.time.isoformat() if isinstance(message.time, datetime) else ""
        recipient = message.recipient or question_record.DefaultQuestionRecipient.PAGE
        yield key, question_record.Question(message.source_slot, asked, message.words, recipient=recipient)


@dataclass(frozen=True)
class _ItemChanges:
    """The rows and the merge checks of one item as it was read."""
    item: ListItem
    rows: tuple[tuple[str, dict[str, str]], ...]
    proving: frozenset[str]


_kept_changes: dict[str, _ItemChanges] = {}


def _item_changes(item: ListItem) -> _ItemChanges:
    """Decode the changes of an item again only when the item is a new object."""
    kept = _kept_changes.get(item.id)
    if kept is None or kept.item is not item:
        kept = _kept_changes[item.id] = _ItemChanges(item, tuple(item_rows(item)), frozenset(_proving_steps(item)))
    return kept


class NoChangeHolder(Enum):
    ABSENT = "no List item holds this change"


class _ChangeRows:
    """The changes of the given items. Only an Index promises the full List."""

    def __init__(self, items: dict[str, ScannedListRow]) -> None:
        self.items: dict[str, ScannedListRow] = items
        self.entries: dict[str, dict[str, dict[str, str]]] = {}
        self.requests: dict[str, str] = {}
        self.holders: dict[str, str] = {}
        self.proving: dict[str, dict[str, str]] = {}
        for saved in self.items.values():
            self.update(saved)

    def update(self, saved: ScannedListRow) -> None:
        item = saved.item
        self.items[item.id] = saved
        changes = _item_changes(item)
        for key, row in changes.rows:
            holder = self.holders.get(key)
            if holder and holder != item.id:
                other = self.items[holder]
                if key in other.item.record_details and _api().change_holder((other, saved), key) is other:
                    continue
            details = cast(ChangeDetails, item.record_details[key])
            self.holders[key] = item.id
            self.entries.setdefault(details["listing"], {})[key] = row.copy()
            if native(key) and not details.get("withdrawn"):
                merge = details["merge"]
                if f"change:{merge}:{key}" in changes.proving:
                    self.proving.setdefault(merge, {})[item.id] = key
            if details["request"]:
                for request in details["request"].split(", "):
                    self.requests[request] = key


class Index(_ChangeRows):
    """Read the List once. Include each write in the remaining work of the same command."""

    def __init__(self) -> None:
        super().__init__(list_records.read_kept_items(_api().change_item_records))
        self.preview: int = 1
        for identity in set(_kept_changes) - self.items.keys():
            _ = _kept_changes.pop(identity, None)


@dataclass
class _Request:
    """The facts of one command. A press of the page server also reads the List again after a write of its process."""
    follows_writes: bool = False
    writes: int = -1

    @cached_property
    def moved(self) -> bool:
        return list_settings.is_moved(list_settings.Family.CHANGES)

    @cached_property
    def entries(self) -> Index:
        return Index()


@dataclass
class _NamedRequest(_Request):
    """A page read of the changes with these keys. A read of a different change reads the full List."""
    keys: frozenset[str] = frozenset()

    @cached_property
    def named(self) -> _ChangeRows:
        return _ChangeRows(_api().change_items_holding(self.keys))


_current = ContextVar[_Request | None]("change_request", default=None)


def session[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Read the List once for one command."""
    return _with_request(function, _Request)


def press[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Read the List once for one press. Its other writers and the other presses also change the List."""
    return _with_request(function, lambda: _Request(follows_writes=True))


def _with_request[**P, R](function: Callable[P, R], request: Callable[[], _Request]) -> Callable[P, R]:
    @wraps(function)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        if _current.get() is not None:
            return function(*args, **kwargs)
        token = _current.set(request())
        try:
            return function(*args, **kwargs)
        finally:
            _current.reset(token)
    return run


@contextmanager
def named(keys: Iterable[str]) -> Generator[None]:
    """Read only the items that hold these changes. A request that is already open keeps its own read."""
    if _current.get() is not None:
        yield
        return
    token = _current.set(_NamedRequest(keys=frozenset(keys)))
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def stored_rows() -> Generator[None]:
    """Read the change tables as they were at the move."""
    request = _Request()
    request.moved = False
    token = _current.set(request)
    try:
        yield
    finally:
        _current.reset(token)


def moved() -> bool:
    return (_current.get() or _Request()).moved


def index() -> Index:
    request = _current.get() or _Request()
    if request.follows_writes and request.writes != (writes := record_store.item_writes()):
        drop_index()
        request.writes = writes
    return request.entries


def _rows_of(keys: Collection[str]) -> _ChangeRows:
    """Give rows that show if an item holds each of these changes."""
    request = _current.get()
    if isinstance(request, _NamedRequest) and "entries" not in vars(request) and request.keys.issuperset(keys):
        return request.named
    return index()


def holder(key: str) -> ScannedListRow | NoChangeHolder:
    """Give the item that holds this change."""
    changes = _rows_of((key,))
    return changes.items[changes.holders[key]] if key in changes.holders else NoChangeHolder.ABSENT


type ShownChanges = tuple[dict[str, str], dict[str, tuple[object, ...]]]


def shown_changes() -> ShownChanges:
    """Give the facts of each change on the Review page: its item, its row, its details and its questions."""
    if not moved():
        return {}, {}
    entries = index()
    facts: dict[str, tuple[object, ...]] = {}
    for identity, saved in entries.items.items():
        if rows := _item_changes(saved.item).rows:
            details = saved.item.record_details
            facts[identity] = rows, details, tuple(pair for pair in saved.item.filed_exchanges if pair.source_key in details)
    return entries.holders, facts


def drop_index() -> None:
    """Discard the facts that the command read before it took the write lock."""
    request = _current.get()
    if request is not None:
        for name in vars(request).keys() & {"entries", "named"}:
            del vars(request)[name]


def last_key(identity: str) -> str:
    saved = index().items.get(identity)
    if saved is not None:
        for report in reversed(list_records.item_reports(saved.item)):
            if report.kind is ReportKind.CHANGE and report.evidence_key in saved.item.record_details:
                return report.evidence_key
    return ""


def paths(folder: Path) -> list[Path]:
    return [folder / name for name in index().entries] if moved() else []


def path_for(folder: Path, key: str) -> Path | None:
    if moved():
        return next((folder / name for name, entries in _rows_of((key,)).entries.items() if key in entries), None)
    return None


def rows(path: Path) -> list[dict[str, str]]:
    return [dict(row) for row in index().entries.get(path.name, {}).values()] if moved() else []


def selected_rows(path: Path, numbers: Collection[str]) -> list[dict[str, str]]:
    """Give the rows with these numbers, in the order of rows()."""
    entries = _rows_of([row_key(path, number) for number in numbers]).entries.get(path.name, {})
    return [row.copy() for row in entries.values() if row["#"] in numbers]


def listing(item: ListItem, key: str) -> Path:
    """Give the review list of one change of this item."""
    details = cast(ChangeDetails, item.record_details[key])
    return change_routing.lists_directory() / Path(details["listing"]).name


def row_key(path: Path, row: str) -> str:
    return qualified(path.stem.removeprefix(change_routing.PREFIX), row)


def _text(store: record_store.NumberedRecords, before: ListItem, item: ListItem,
          original: record_store.RecordText, lines: dict[int, str]) -> record_store.RecordText:
    """Keep the original bytes of unrelated fields and log entries."""
    api = _api()
    old = store.parse_text(item.id, api.change_backfill_item_text(before)).fields
    encoded = store.parse_text(item.id, api.change_backfill_item_text(item)).fields
    fields = original.fields.copy()
    for name in old.keys() | encoded.keys():
        if old.get(name) != encoded.get(name):
            if name in encoded:
                fields[name] = encoded[name]
            else:
                _ = fields.pop(name, None)
    _, log = list_records.item_sections(original.fields, original.body)
    body = original.body.removesuffix(log)
    body += "\n".join(lines.get(id(entry)) or api.moved_log_lines((entry,)) for entry in item.log)
    if item.log and log.endswith("\n"):
        body += "\n"
    return record_store.RecordText(fields, body)


@contextmanager
def locked_items(identities: Collection[str]) -> Generator[dict[str, ListItem]]:
    """Read under the store locks. Publish each changed item once after all edits succeed."""
    with _locked_items(identities, rollback=True) as items:
        yield items


@contextmanager
def _locked_items(identities: Collection[str], *, rollback: bool,
                  current: Index | None = None) -> Generator[dict[str, ListItem]]:
    # Another thread can remove an item after the caller read the index.
    current = current or index()
    if missing := [identity for identity in identities if identity not in current.items]:
        raise _errors().RowNotListed(f"{', '.join(missing)} is not on the List")
    keepers = {identity: current.items[identity].keeper for identity in identities}
    stores = {keeper: list_records.item_store(keeper) for keeper in sorted(set(keepers.values()))}
    with ExitStack() as locks:
        for store in stores.values():
            _ = locks.enter_context(store.locked())
        originals: dict[str, record_store.RecordText] = {}
        before: dict[str, ListItem] = {}
        lines: dict[int, str] = {}
        for identity, keeper in keepers.items():
            store = stores[keeper]
            text = originals[identity] = store.read(identity)
            item = before[identity] = list_records.read_item(store, identity, text.fields, text.body)
            _, log = list_records.item_sections(text.fields, text.body)
            lines.update(zip(map(id, item.log), log.removesuffix("\n").split("\n") if log else (), strict=True))
        items = before.copy()
        yield items
        updates = {name: _text(stores[keepers[name]], before[name], item, originals[name], lines)
                   for name, item in items.items() if item != before[name]}
        published: list[str] = []
        try:
            for name, text in updates.items():
                _api().save_change_text(stores[keepers[name]], items[name], text)
                published.append(name)
        except Exception:
            if not rollback:
                drop_index()
                raise
            for name in reversed(published):
                _api().save_change_text(stores[keepers[name]], before[name], originals[name])
            raise
        # Refresh the source before selecting the holder, even when the retry only removed the source copy.
        for name in (updates if rollback else reversed(items)):
            current.update(ScannedListRow(keepers[name], items[name]))
        request = _current.get()
        if request is not None and vars(request).get("entries") is current:
            # The index has these writes.
            request.writes += len(published)


@contextmanager
def _locked_change(key: str, row: str, destination: str = "") -> Generator[tuple[str, dict[str, ListItem]]]:
    with record_store.list_destination_lock():
        for attempt in range(2):
            if attempt:
                drop_index()
            current = index()
            identity = current.holders.get(key)
            if not identity or destination and destination not in current.items:
                continue
            if identity == destination:
                # A stop can leave both copies. Finish the removal even if the index chose the destination.
                identity = next((name for name, saved in current.items.items()
                                 if name != destination and key in saved.item.record_details), identity)
            names = (destination, identity) if destination else (identity,)
            with _locked_items(names, rollback=not destination, current=current) as items:
                if key in items[identity].record_details:
                    yield identity, items
                    break
        else:
            raise _errors().RowNotListed(f"{row} is not on the change review list")


@session
def edit_change(path: Path, row: str, edit: Callable[[ListItem, str], ListItem]) -> None:
    key = row_key(path, row)
    with _locked_change(key, row) as (identity, items):
        items[identity] = edit(items[identity], key)


def _with_events(item: ListItem, key: str, events: tuple[review_events.ReviewLog, ...]) -> ListItem:
    change_move = mapping()

    indexed = _events(item).get(key, {})
    previous = tuple(indexed.values())
    if events == previous:
        return item
    positions = list(indexed)
    log = list(item.log)
    # The writers append, correct one event, or insert before a saved event.
    start = next((i for i, pair in enumerate(zip(previous, events)) if pair[0] != pair[1]), len(previous))
    count = len(events) - len(previous)
    if count:
        at = positions[start] if start < len(positions) else len(log)
        if at < len(log) and isinstance(log[at].what, list_records.ChangeVerdict) and _receipt(item, at):
            at -= 1
        log[at:at] = [change_move.event(key, event) for event in events[start:start + count]]
    else:
        for i, event in enumerate(events):
            if previous[i] != event and not isinstance(log[positions[i]].what, list_records.ChangeVerdict):
                log[positions[i]] = change_move.event(key, event)
    return replace(item, log=tuple(log))


def with_event(item: ListItem, key: str, event: review_events.ReviewLog) -> ListItem:
    """Add one event to the log of a change, for a caller that saves the item."""
    return _with_events(item, key, review_events.append(tuple(_events(item).get(key, {}).values()), event))


def changed_cells(item: ListItem, key: str, row: dict[str, str]) -> ListItem:
    """Apply the differences from one row callback. Keep the full merge and the original request."""
    change_move = mapping()

    before = cells(item, key)
    if before == row:
        return item
    details = cast(ChangeDetails, item.record_details[key]).copy()
    path = Path(details["listing"])
    mapped = change_move.details(path, row, {})
    original = change_move.details(path, before, {})
    previous = details.get("verdict")
    if previous and previous != mapped.get("verdict"):
        earlier = details.get("earlier_verdicts", [])
        if previous not in earlier:
            details["earlier_verdicts"] = [*earlier, previous]
    for field, value in mapped.items():
        if value != original.get(field):
            cast(dict[str, object], cast(object, details))[field] = value
    if "verdict" not in mapped:
        _ = details.pop("verdict", None)
    if before["Change"] != row["Change"]:
        report = next(r for r in list_records.item_reports(item) if r.kind is ReportKind.CHANGE and r.evidence_key == key)
        item = list_records.with_report(item, replace(report, words=row["Change"]))
    item = _with_events(item, key, review_events.decode(row.get("Review log", "")))
    return replace(item, record_details={**item.record_details, key: details})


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


def _proving_steps(item: ListItem) -> set[str]:
    if item.item_type is not list_records.ItemType.TASK or list_records.shown_step(item) is not list_records.WorkStep.PROVING:
        return set()
    return {entry.what.event_id for entry in item.log
            if isinstance(entry.what, list_records.StepStarted) and entry.source == "change review"
            and entry.what.working_count == item.working_count}


def _proving(item: ListItem, merge: str, key: str) -> bool:
    return f"change:{merge}:{key}" in _proving_steps(item)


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


def route_change(item: ListItem, key: str, owner: staff.StaffId) -> ListItem:
    details = cast(ChangeDetails, item.record_details[key]).copy()
    details["routing_producer"] = owner
    return replace(item, record_details={**item.record_details, key: details})


def validation_attempt(details: ChangeDetails, attempt: str) -> ChangeValidation | None:
    current = details.get("validation")
    if current and current.get("attempt") == attempt:
        return current
    return next((saved for saved in details.get("earlier_validations", []) if saved.get("attempt") == attempt), None)


def finish_validation(item: ListItem, key: str, attempt: str, result: str) -> ListItem:
    details = cast(ChangeDetails, item.record_details[key]).copy()
    current = details.get("validation")
    if not attempt or not current or current.get("attempt") != attempt:
        return item
    details["validation"] = {**current, "completed_validation": attempt, "result": result}
    return replace(item, record_details={**item.record_details, key: details})


def pending_validation(details: ChangeDetails) -> ChangeValidation | None:
    """Return the current attempt until the reviewer completes it."""
    validation = details.get("validation")
    if validation and validation.get("attempt") and validation.get("attempt") != validation.get("completed_validation"):
        return validation
    return None


def _attach(item: ListItem, key: str, words: str, details: ChangeDetails) -> ListItem:
    report = ListReport(ReportKind.CHANGE, key, words, details["request"] or list_records.NoReportScope.NATIVE_RECORD)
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
         assign: Callable[[str], str] = str,
         requester: staff.StaffId | list_exchange.Nate = list_exchange.Nate.USER) -> dict[str, str]:
    _ = details.setdefault("entry", 1)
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
        key = assign(key)
        if identity:
            item = preserve_type(item)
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
            preview: bool, warn: Callable[[str], None], *, live: bool, assign: Callable[[str], str]) -> dict[str, str]:
    warnings: list[str] = []
    label = details["merge"] or details["request"] or item.change
    work = selection(item, item.work_item, index().items, label, warnings)
    if isinstance(work, WorkListItem):
        row = save(path, work.identity, item.change, details, preview, assign=assign)
    else:
        router = change_routing.StaffRouting(record, {}, sources=[])
        cells = {"Producer": details.get("routing_producer", details["producer"]), "Production": details["production"], "Change": item.change}
        owner = owner_for(router, cells, path, production, record)
        row = save(path, "", item.change, details, preview, owner=owner, requester=requester or owner, live=live, assign=assign)
        warn_reason(item, row["#"], row["Item"], warnings)
    for warning in warnings:
        warn(warning)
    return row


def enrich(path: Path, row: dict[str, str], item: Visible, image: str, request: tuple[str, int], preview: bool) -> dict[str, str]:
    """Put the unit's line on the entry. The entry takes the request of that line, so the next scan finds it."""
    key = row_key(path, row["#"])
    identity = index().holders[key]
    def update(saved: ListItem) -> ListItem:
        changed = changed_cells(saved, key, {**cells(saved, key), "Change": item.change,
                                             "How to check": item.how(), "Image": image})
        details = cast(ChangeDetails, changed.record_details[key]).copy()
        if "entry" not in details:
            return changed
        details["request"], details["entry"] = request
        changed = list_records.map_reports(changed, lambda report: replace(report, submission_scope=request[0])
                                           if report.kind is ReportKind.CHANGE and report.evidence_key == key else report)
        return replace(changed, record_details={**changed.record_details, key: details})
    if preview:
        _edit(identity, update, True)
    else:
        with locked_items((identity,)) as items:
            items[identity] = update(items[identity])
    return index().entries[path.name][key]


def preserve_type(item: ListItem) -> ListItem:
    if (item.item_type is list_records.NoItemType.ABSENT and not list_records.item_reports(item)
            and list_settings.read_model(list_records.folder(index().items[item.id].keeper)) is list_settings.Model.NEW):
        return replace(item, item_type=list_records.item_type(item))
    return item


def _change_report(report: ListReport, key: str) -> bool:
    return report.evidence_key == key and report.kind in (ReportKind.CHANGE, ReportKind.VALIDATION)


def _remove(item: ListItem, key: str) -> ListItem:
    reports = [report for report in list_records.item_reports(item) if not _change_report(report, key)]
    details = item.record_details.copy()
    del details[key]
    return replace(item, report=reports[0] if reports else list_records.NoListReport.ABSENT,
                   later_reports=tuple(reports[1:]), record_details=details,
                   reviews=tuple(link for link in item.reviews if link != key))


def _belongs(entry: list_records.ItemChange, key: str) -> bool:
    what = entry.what
    return (dict(entry.extra_keys).get("change") == key
            or isinstance(what, list_records.ChangeVerdict) and what.evidence_key == key
            or isinstance(what, list_records.ReturnedAnswer) and what.identity.source_key == key)


def _split_messages(source: ListItem, key: str) -> tuple[ListItem, set[str]]:
    thread = source.conversation
    if not thread:
        return source, set()
    ids = {m.id for m in thread.messages if m.id.startswith(key + "/")}
    for message in thread.messages:
        if message.reply_to in ids:
            ids.add(message.id)
    if not ids:
        return source, set()
    remaining = tuple(m for m in thread.messages if m.id not in ids)
    kept = None
    if remaining:
        kept = replace(thread, messages=remaining, cancelled=thread.cancelled - ids,
                       first=remaining[0].id if thread.first in ids else thread.first)
        turn = kept.next_turn(end=thread.turn is list_exchange.ConversationTurn.CLOSED,
                              reopen=source.state is list_records.ItemState.ANSWERED)
        kept = replace(kept, turn=turn)
    return replace(source, conversation=kept), ids


def without_change_messages(item: ListItem) -> ListItem:
    """Keep only the conversation that has no part in a change. Its turn does not count a question on a change."""
    for key in item.record_details:
        item, _ = _split_messages(item, key)
    return item


def _move_messages(source: ListItem, target: ListItem, key: str) -> tuple[ListItem, ListItem]:
    thread = source.conversation
    source, ids = _split_messages(source, key)
    if not thread or not ids:
        return source, target
    incoming = tuple(m for m in thread.messages if m.id in ids)
    saved = target.conversation or replace(thread, messages=(), first=incoming[0].id, cancelled=frozenset())
    messages = {m.id: m for m in saved.messages}
    for message in incoming:
        if key in target.record_details:
            messages[message.id] = message
        elif messages.setdefault(message.id, message) != message:
            raise list_records.ListError(f"{target.id}: conflicting message for {message.id}.")
    saved = replace(saved, messages=tuple(messages.values()), cancelled=saved.cancelled | (thread.cancelled & ids))
    ended = saved.turn is list_exchange.ConversationTurn.CLOSED and thread.turn is list_exchange.ConversationTurn.CLOSED
    saved = replace(saved, turn=saved.next_turn(end=ended, reopen=target.state is list_records.ItemState.ANSWERED))
    return source, replace(target, conversation=saved)


@session
def transfer(path: Path, row: str, destination: str, expected: str = "") -> None:
    key = row_key(path, row)
    with _locked_change(key, row, destination) as (identity, items):
        if expected and identity not in (expected, destination):
            raise _errors().ChangeReviewError(f"{key}: the Review Item must be {expected} or {destination}")
        source, target = items[identity], items[destination]
        target = replace(target, reviews=tuple(dict.fromkeys((*target.reviews, key))))
        if identity == destination:
            items[identity] = target
            return
        retry = key in target.record_details
        keep_target = False
        if retry:
            rows = [replace(index().items[item.id], item=item) for item in (source, items[destination])]
            keep_target = _api().change_holder(rows, key).item.id == destination
        if keep_target:
            source, _ = _split_messages(source, key)
        else:
            source, target = _move_messages(source, target, key)
        pairs = tuple(pair for pair in source.filed_exchanges if pair.source_key == key)
        reads = frozenset(mark for mark in source.legacy_read_replies
                          if (mark.startswith(key + "/") if isinstance(mark, str) else mark.source_key == key))
        events = tuple(_events(source).get(key, {}).values())
        mark = _errors().LIST_VERDICT_MARK
        receipts = {"change-verdict:" + event.feedback_request_id.removeprefix(mark)
                    for event in events if event.feedback_request_id.startswith(mark)}

        def belongs(entry: list_records.ItemChange) -> bool:
            return (_belongs(entry, key) or isinstance(entry.what, list_records.PageRequest)
                    and entry.what.request in receipts)

        entries = tuple(entry for entry in source.log if belongs(entry))
        marks = [list_records.read_through(entry) for entry in source.log
                 if isinstance(entry.what, list_records.MarkedRead)]
        if marks:
            through = max(marks)
            if any(review_events.is_staff_reply(event) and event.time <= through for event in events):
                change_move = mapping()
                entries += (change_move.event(key, review_events.ReviewLog(through, "nate", "Marked read")),)
        items[identity] = replace(_remove(source, key),
            log=tuple(entry for entry in source.log if not belongs(entry)),
            filed_exchanges=tuple(pair for pair in source.filed_exchanges if pair.source_key != key),
            legacy_read_replies=source.legacy_read_replies - reads)
        if keep_target:
            return
        target = preserve_type(target)
        for report in list_records.item_reports(source):
            if _change_report(report, key):
                target = list_records.with_report(target, report)
        if retry:
            # Replace the first copy in order. Two real events can have the same words.
            incoming = iter(entries)
            log = tuple(next(incoming, entry) if belongs(entry) else entry for entry in target.log)
            target = replace(target, log=log,
                filed_exchanges=tuple(pair for pair in target.filed_exchanges if pair.source_key != key))
            entries = tuple(incoming)
        items[destination] = replace(target, log=target.log + entries,
            record_details={**target.record_details, key: source.record_details[key]},
            filed_exchanges=target.filed_exchanges + pairs, legacy_read_replies=target.legacy_read_replies | reads)


@contextmanager
def take_back_batch(merges: Collection[str]) -> Generator[None]:
    """Read one index under the destination lock for all merges."""
    if not merges:
        yield
        return
    with record_store.list_destination_lock():
        drop_index()
        _ = index()
        yield


def publish_rows(path: Path, production: Path, record: staff.StaffSnapshot, items: list[Visible],
                 images: dict[int, str], identities: list[str], producers: list[str], merge: str,
                 live: str, requests: list[tuple[str, int]], urgency: str, requester: staff.StaffId | list_exchange.Nate | None,
                 preview: bool, warn: Callable[[str], None], *, before_push: bool,
                 assign: Callable[[int, str], str]) -> list[dict[str, str]]:
    saved: list[dict[str, str]] = []
    for position, image in images.items():
        item = items[position]
        request, entry = requests[position]
        details: ChangeDetails = {
            "live": live, "merge": merge, "check": item.how(), "image": image,
            "production": identities[position], "producer": producers[position], "from_record": item.from_record,
            "listing": path.name, "request": request, "entry": entry, "urgency": urgency,
        }
        saved.append(_publish(path, item, production, record, requester, details, preview, warn, live=not before_push,
                              assign=lambda key, position=position: assign(position, key)))
    return saved
