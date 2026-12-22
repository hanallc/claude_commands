"""Read user actions and rebuild requirements for the console and status line."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
from enum import StrEnum
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

from scripts.production import list_records
from scripts.for_you.action import (
    PRICE_READ_REQUESTER, SERVICE_REQUESTER_KEYS, ActionClearCheck, ActionStore, ActionStoreError,
    UserAction, action_id,
)
from scripts.direct import recorder_state
from scripts.lib import atomic_file, conf, file_lock, tailscale
from scripts.lib.user_zone import shown_time, user_zone
from scripts.production import (
    change_routing, list_exchange, record_store, refused_actions, staff, update_registration,
)
from scripts.rebuild import need
from scripts.review_links import page_frame, refusal_answer_index, review_items
from scripts.review_links.for_you_rows import (
    AWS_PRICE_CARD, GITHUB_ACCESS_CARD as GITHUB_ACCESS_CARD, MANUAL_CARD, REBUILD_CARD,
    CardKind, ForYouRow as ForYouRow, RebuildRequest, Requesters, requester_chain as requester_chain,
)
from scripts.statusline import rebuild_row
from scripts.whoami import github_unlock

if TYPE_CHECKING:
    from scripts.review_links.change_page import DeliveryStatus


@dataclass(frozen=True)
class UnavailableSource:
    """A source failure and whether it leaves its count known."""

    source: str
    reason: str
    partial: bool = False


@dataclass(frozen=True)
class KnownOpenCount:
    """The complete number of open machine cards and agent actions."""

    value: int


class ForYouCountPart(StrEnum):
    STAFF = "staff"
    LIST = "List"
    ACTIONS = "actions"
    REFUSAL_QUESTIONS = "refusal questions"
    REBUILD_REQUESTS = "rebuild requests"
    REBUILD_COMPARISON = "rebuild comparison"


@dataclass(frozen=True)
class StaleOpenCount:
    """The count with one or more parts from an earlier complete read."""

    value: int
    kept_parts: tuple[ForYouCountPart, ...]


@dataclass(frozen=True)
class PartialOpenCount:
    """The count that includes readable records from an incomplete source."""

    value: int
    affected_parts: tuple[ForYouCountPart, ...]


@dataclass(frozen=True)
class UnavailableOpenCount:
    """At least one count part has no usable value."""


type ForYouOpenCount = KnownOpenCount | StaleOpenCount | PartialOpenCount | UnavailableOpenCount


@dataclass(frozen=True)
class CountFromRows:
    """Count the rows when the caller supplies an already assembled snapshot."""


@dataclass(frozen=True)
class CurrentCountPart[T]:
    """A count part from a complete read of its source."""

    value: T


@dataclass(frozen=True)
class KeptCountPart[T]:
    """A count part that uses an earlier observation."""

    value: T


@dataclass(frozen=True)
class ReadableCountPart[T]:
    """A count part that uses the available facts from an incomplete source."""

    value: T


@dataclass(frozen=True)
class MissingCountPart:
    """The current read failed and there is no earlier value."""


type AvailableCountPart[T] = CurrentCountPart[T] | KeptCountPart[T] | ReadableCountPart[T]
type CountPartRead[T] = AvailableCountPart[T] | MissingCountPart


def _open_count(actions: CountPartRead[int], requests: CountPartRead[frozenset[str]],
                compared: AvailableCountPart[set[str]]) -> ForYouOpenCount:
    if isinstance(actions, MissingCountPart) or isinstance(requests, MissingCountPart):
        return UnavailableOpenCount()
    value = actions.value + len(requests.value | compared.value)
    parts = ((ForYouCountPart.ACTIONS, actions), (ForYouCountPart.REBUILD_REQUESTS, requests),
             (ForYouCountPart.REBUILD_COMPARISON, compared))
    affected = tuple(part for part, result in parts if not isinstance(result, CurrentCountPart))
    if any(isinstance(result, ReadableCountPart) for _, result in parts):
        return PartialOpenCount(value, affected)
    return StaleOpenCount(value, affected) if affected else KnownOpenCount(value)


class OtherActionCountUnavailable(StrEnum):
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class StatusLineActions:
    """The waiting rebuilds and the count of other open actions."""

    rebuild_machines: tuple[str, ...] = ()
    other_count: int | OtherActionCountUnavailable = OtherActionCountUnavailable.UNAVAILABLE
    partial: bool = False
    rebuild_reasons: Mapping[str, str] = field(default_factory=dict[str, str])

    def rebuild_text(self) -> str:
        return rebuild_row.rebuild_names(self.rebuild_machines, self.rebuild_reasons)


@dataclass(frozen=True)
class ForYouSnapshot:
    """The rows, staff names, and source failures from one read."""

    rows: tuple[ForYouRow, ...]
    unavailable: tuple[UnavailableSource, ...]
    rebuild_machines: tuple[str, ...] = ()
    comparison_refresh_due: bool = False
    comparison_deadline: int = 0
    rebuild_reasons: Mapping[str, str] = field(default_factory=dict[str, str])
    count: ForYouOpenCount | CountFromRows = CountFromRows()
    members: staff.StaffSnapshot = staff.StaffSnapshot(())
    uses_retained_store_count: bool = False

    @property
    def open_rows(self) -> tuple[ForYouRow, ...]:
        return tuple(row for row in self.rows if row.status == "open")

    @property
    def open_count(self) -> ForYouOpenCount:
        if not isinstance(self.count, CountFromRows):
            return self.count
        value = len(self.open_rows)
        if not self.unavailable:
            return KnownOpenCount(value)
        # Skipped records leave the readable rows countable; any other failure leaves no count.
        if all(source.partial for source in self.unavailable):
            return PartialOpenCount(value, (ForYouCountPart.ACTIONS,))
        return UnavailableOpenCount()

    def count_with_current_stores(self, *, allow_partial: bool = False) -> KnownOpenCount | UnavailableOpenCount:
        """Return the count if both stores supply current data. Allow skipped records on request."""
        count = self.open_count
        if isinstance(count, KnownOpenCount):
            return count
        comparison_only = (ForYouCountPart.REBUILD_COMPARISON,)
        if isinstance(count, StaleOpenCount) and count.kept_parts == comparison_only:
            return KnownOpenCount(count.value)
        if isinstance(count, PartialOpenCount) and (count.affected_parts == comparison_only
                                                    or allow_partial and not self.uses_retained_store_count):
            return KnownOpenCount(count.value)
        return UnavailableOpenCount()

    def status_line_actions(self) -> StatusLineActions:
        if any(not source.partial for source in self.unavailable):
            return StatusLineActions(self.rebuild_machines, rebuild_reasons=self.rebuild_reasons)
        count = sum(row.kind == "action" and row.status == "open" for row in self.rows)
        return StatusLineActions(self.rebuild_machines, count, partial=bool(self.unavailable),
                                 rebuild_reasons=self.rebuild_reasons)


def _request(value: Mapping[str, object], names: Mapping[str, str], waiting_work: Callable[[str], str]) -> RebuildRequest:
    fields: dict[str, str] = {}
    for key in ("machine", "reason", "requested_by", "concerns", "created_at", "id", "nixos_commit"):
        item = value.get(key, "") if key == "reason" else value[key]
        if not isinstance(item, str):
            raise ValueError(f"{key}: expected text.")
        fields[key] = item
    if fields["machine"] not in ("natedev", "mac"):
        raise ValueError("Unknown rebuild machine.")
    created_at = need.request_time(fields["created_at"]).isoformat()
    requester = fields["requested_by"]
    concerns = fields["concerns"]
    return RebuildRequest(fields["machine"], fields["reason"].strip(), names.get(requester, requester),
                          names.get(concerns, concerns), created_at, waiting_work(concerns), requester)


def _watch_completed_requests(watch: need.SourceWatch) -> None:
    """Track archive changes for the cache without reading completed requests."""
    folder = need.needs_folder() / "done"
    watch.watch(folder)
    try:
        for path in folder.iterdir():
            if path.suffix == ".json":
                watch.watch(path)
    except FileNotFoundError:
        if not watch.verified_absence(folder):
            watch.mark_incomplete()
    except OSError:
        watch.mark_incomplete()


def action_row(record: UserAction, requester: str, *, requesters: Requesters | None = None) -> ForYouRow:
    """Show the stored action with the close line for its kind."""
    kind = action_card_kind(record)
    service = bool(kind.check)
    return ForYouRow(record.key, "action", record.title, record.command, record.machine, record.cwd,
                     requester, record.reason, record.waits, record.created_at, record.status, record.completion,
                     record.evidence or record.withdraw_reason, updated_at=record.updated_at,
                     requester_reference=record.requested_by, card_kind=kind,
                     occurrence=f"{record.key}/{record.clear_revision()}",
                     decision=None if service else record.decision, tab="" if service else record.tab,
                     item=record.item, requesters=requesters)


OLD_REQUEST_AGE = timedelta(days=1)


@dataclass(frozen=True)
class RequestTime:
    moment: datetime
    label: str


def requested_at(row: ForYouRow, zone: tzinfo) -> RequestTime | None:
    """Use the original request time even after an update."""
    moment = row.request_time(zone)
    if moment is None:
        return None
    try:
        return RequestTime(moment, shown_time(moment, zone, labeled=True))
    except OverflowError:
        return None


def review_item(row: ForYouRow, members: staff.StaffSnapshot, *, zone: ZoneInfo | None = None) -> review_items.ReviewItem:
    """Place one action in the shared Review table."""
    requester = row.requester_reference or row.requested_by
    owner = staff.StaffId(row.requested_by or 'Not recorded')
    if requester in SERVICE_REQUESTER_KEYS:
        owner = staff.StaffId(requester)
    elif row.kind == 'action':
        member = members.resolve_member_reference(requester)
        if isinstance(member, staff.StaffRow):
            owner = member.id
            row = replace(row, requesters=Requesters(members))
    elif row.requester_reference:
        member = members.by_member_reference(row.requester_reference)
        if member is not None:
            owner = member.id
    state = {'open': review_items.ReviewState.OPEN, 'done': review_items.ReviewState.DONE,
             'withdrawn': review_items.ReviewState.DONE, 'unknown': review_items.ReviewState.WAITING}[row.status]
    zone = zone or user_zone()
    filed = review_items.moment(row.created_at, zone) if row.created_at else datetime.fromtimestamp(0, zone)
    updated = review_items.moment(row.updated_at, zone) if row.updated_at else filed
    actions = ('done',) if row.status == 'open' and row.completion == 'manual' else ()
    identity = row.key[:15] if row.kind == 'action' else row.key
    return review_items.ReviewItem(
        row.key, identity, review_items.ReviewType.FOR_YOU, owner, owner, row.title, state,
        review_items.ReviewTimes(filed, updated), (), actions, review_items.ForYouSource(row, _read_review_item),
    )


def _read_review_item(key: str, previous: ForYouRow, members: staff.StaffSnapshot) -> review_items.ReviewItem:
    if previous.kind == 'action':
        record = ActionStore().get(key)
        requester = next((member.name for member in members.rows
                          if record.requested_by in (member.id, member.current_session)), record.requested_by)
        return review_item(action_row(record, requester), members)
    for row in read(members=members).rows:
        if row.key == key:
            return review_item(row, members)
    raise review_items.ReviewRecordMissing('This item is no longer on the list.')


def action_card_kind(record: UserAction) -> CardKind:
    """Use the stored action identity to select its kind."""
    if record.requested_by == PRICE_READ_REQUESTER and record.dedupe_key == "aws-price-read":
        return AWS_PRICE_CARD
    if record.dedupe_key == "github-access":
        return GITHUB_ACCESS_CARD
    words = re.search(r" \(type in the ([^()\n]+) tab\)$", record.command)
    if words is not None and record.dedupe_key.startswith(f"{words[1]}-word-"):
        return CardKind(direction=f"Type in the {words[1]} tab.")
    return MANUAL_CARD


def rebuild_clear_path(card_id: str) -> Path | None:
    """Return the receipt path for a rebuild occurrence ID."""
    match = re.fullmatch(r"rebuild/([a-z0-9_-]+)/([a-f0-9]{64})", card_id)
    if match is not None and match[1] in rebuild_row.MACHINES:
        return ActionStore().folder / "cleared-rebuilds" / f"{match[1]}-{match[2]}"
    return None


def action_clear_parts(card_id: str) -> tuple[str, str | ActionClearCheck]:
    """Read the action key and the revision supplied by the Clear form."""
    identifier, separator, revision = card_id.removeprefix("action/").partition("/")
    if separator and re.fullmatch(r"[a-f0-9]{64}", revision) is None:
        raise ValueError("Choose a For you card to clear.")
    return action_id(identifier), revision if separator else ActionClearCheck.UNCHANGED_SINCE_CREATION


def refusal_close_parts(card_id: str) -> tuple[staff.StaffId, str, str]:
    match = re.fullmatch(r"close-refusal/([A-Za-z0-9][A-Za-z0-9_.-]*)/([^/]+)/(initial|refusal:[a-f0-9]{64})", card_id)
    if match is None or not (update_registration.is_refusal_question_file(match[2]) or re.fullmatch(r"L[1-9][0-9]*[.]md", match[2])):
        raise ValueError("Choose a refusal question to close.")
    return staff.StaffId(match[1]), match[2], match[3]


def validate_clear_id(card_id: str) -> None:
    if card_id.startswith(("question/", "list-go/")):
        raise ValueError("Answer the question to close it.")
    if card_id.startswith("close-refusal/"):
        _ = refusal_close_parts(card_id)
    elif card_id.startswith("action/"):
        _ = action_clear_parts(card_id)
    elif rebuild_clear_path(card_id) is None:
        raise ValueError("Choose a For you card to clear.")


def clear_card(card_id: str) -> None:
    """Record a clear for one occurrence."""
    validate_clear_id(card_id)
    if card_id.startswith("close-refusal/"):
        from scripts.production import the_list

        the_list.close_refusal_from_for_you(*refusal_close_parts(card_id))
        return
    if card_id.startswith("action/"):
        key, revision = action_clear_parts(card_id)
        store = ActionStore()
        try:
            _ = store.mark_done(key, evidence="Cleared in For you.", clear_revision=revision)
        except (OSError, ActionStoreError) as error:
            try:
                if store.get(key).status != "open":
                    return
            except ActionStoreError:
                pass
            raise error
        return
    receipt = rebuild_clear_path(card_id)
    assert receipt is not None
    if receipt.is_file():
        return
    snapshot = read(include_running_revision=False, skipped_action=lambda _path, _error: None)
    if not any(row.clear_id == card_id for row in snapshot.open_rows):
        raise ValueError("This rebuild card changed. Refresh For you.")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text_atomic(receipt, card_id + "\n", new_file_mode=0o600)


def action_source_paths() -> tuple[Path, Path, Path]:
    needs = need.needs_folder()
    return ActionStore().folder, needs, needs / "done"


def _refusal_question_paths(sources: list[Path], unavailable: list[UnavailableSource]) -> list[Path]:
    paths: list[Path] = []
    root = record_store.state_root()
    sources.append(root)
    sources.append(root / ".list-exchanges")
    try:
        owners = list(root.iterdir())
    except FileNotFoundError:
        return paths
    except OSError as error:
        unavailable.append(UnavailableSource("refusal questions", str(error), partial=True))
        return paths
    for owner in owners:
        try:
            if not stat.S_ISDIR(owner.stat().st_mode):
                continue
            if owner.name == "list-question-links":
                sources.append(owner)
                for links in owner.iterdir():
                    if links.is_dir():
                        paths.extend(update_registration.list_question_paths(staff.StaffId(links.name), sources))
                continue
            # List 2973 phase 5 removes the old refusal folders.
            folder = owner / "questions"
            sources.append(folder)
            paths.extend(sorted(path for path in folder.iterdir() if path.match(refusal_answer_index.SOURCE_PATTERN)))
        except FileNotFoundError:
            continue
        except OSError as error:
            unavailable.append(UnavailableSource(f"refusal questions for {owner.name}", str(error), partial=True))
    sources.extend(paths)
    return paths


def _refusal_answer_deliveries(questions: Mapping[Path, update_registration.QuestionRecord],
                               sources: list[Path], unavailable: list[UnavailableSource],
                               status: DeliveryStatus | None) -> dict[Path, refusal_answer_index.RefusalAnswerDelivery]:
    """Read the indexed status of active Studio deliveries."""
    from scripts.review_links import change_page

    try:
        if status is None:
            status = change_page.DeliveryStatus(change_routing.review_root(sources=sources))
    except (OSError, ValueError) as error:
        unavailable.append(UnavailableSource("refusal answer delivery", str(error), partial=True))
        return {}
    try:
        if not refusal_answer_index.complete(status.root, sources):
            unavailable.append(UnavailableSource("refusal answer delivery", "The index needs repair.", partial=True))
    except OSError as error:
        unavailable.append(UnavailableSource("refusal answer delivery", str(error), partial=True))
    entries: list[tuple[Path, Path]] = []
    for question_path in questions:
        try:
            entries.extend((entry, question_path)
                           for entry in refusal_answer_index.entries(status.root, question_path, sources))
        except OSError as error:
            unavailable.append(UnavailableSource("refusal answer delivery", str(error), partial=True))
    deliveries: dict[Path, refusal_answer_index.RefusalAnswerDelivery] = {}
    for entry, question_path in sorted(entries, key=lambda pair: pair[0].name):
        try:
            answer = refusal_answer_index.read_pending(status.root, entry, sources)
            if isinstance(answer, refusal_answer_index.RefusalAnswerFailed) or question_path not in deliveries:
                deliveries[question_path] = answer
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            unavailable.append(UnavailableSource("refusal answer delivery", str(error), partial=True))
    return deliveries


def _unreadable_studio_item(identity: str, error: Exception) -> UnavailableSource:
    """Name the List item and the damage, with no file path."""
    if isinstance(error, OSError):
        detail = error.strerror or ""
    else:
        first_line = str(error).partition("\n")[0]
        detail = re.sub(rf"^{re.escape(identity)}: (?:invalid [^:]+: )?", "", first_line).rstrip(".")
    source = f"Studio: List item {identity} could not be read"
    return UnavailableSource(f"{source}: {detail}" if detail else source, str(error), partial=True)


def _refusal_question_rows(names: Mapping[str, str], sources: list[Path],
                           unavailable: list[UnavailableSource], status: DeliveryStatus | None, *,
                           requesters: Requesters | None, question_headers_only: bool = False) -> list[ForYouRow]:
    rows: list[ForYouRow] = []
    closed: dict[Path, update_registration.QuestionRecord] = {}
    now = None
    for path in _refusal_question_paths(sources, unavailable):
        try:
            owner = "" if update_registration.list_question_path(path) else path.parent.parent.name
            # TEMPORARY: removed in List 2973 phase 4
            question = (update_registration.read_question_record(path, owner, index_only=True)
                        # TEMPORARY: removed in List 2973 phase 4
                        if question_headers_only else update_registration.read_question_record(path, owner))
        except (OSError, ValueError, update_registration.RegistrationFailure) as error:
            unavailable.append(
                _unreadable_studio_item(path.stem, error)
                if path.stem.startswith("L") and update_registration.list_question_path(path)
                else UnavailableSource(f"refusal question {path.name}", str(error), partial=True))
            continue
        if "permission_refusals" not in question.item:
            continue
        if question.status == "closed":
            if update_registration.closed_by_nate(question.item):
                closed[question.path.resolve()] = question
            continue
        if question.status != "open":
            continue
        from scripts.production import the_list

        if now is None:
            now = the_list.now()
        key = update_registration.staff_question_source_key(question)
        episode = update_registration.staff_question_exchange_id(question.item)
        href = ""
        reason = update_registration.StudioFilingReason.NONE
        if stored := question.item.get("studio_filing_error", ""):
            reason = (update_registration.StudioFilingReason(stored) if stored in update_registration.StudioFilingReason
                      else update_registration.StudioFilingReason.SAVE_ITEM)
        identity = ""
        try:
            route = the_list.exchange_reservation(key)
            if isinstance(route, the_list.ExchangeDestination):
                identity = f"L{route.destination.number}"
            saved = the_list.refusal_studio_item(question, sources=sources, require_receipt=False)
            # A later failure is in the filing receipt, not in the item.
            identity = ""
            if saved is not None:
                destination, item = saved
                if (item.state is list_records.ItemState.CLOSED or (isinstance(item.parked_until, datetime)
                        and the_list.parking_active(item.parked_until, now))):
                    continue
                exchanges = frozenset(exchange for exchange in item.filed_exchanges if exchange.source_key == key)
                if any(exchange.exchange_id == episode and exchange.answer is not list_exchange.QuestionWithoutAnswer.OPEN
                       for exchange in exchanges):
                    continue
                if the_list.confirmed_exchanges(key, destination, exchanges, sources=sources) == exchanges:
                    href = page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(
                        destination.keeper, destination.number, only_item=True)
        except (OSError, ValueError) as error:
            reason = update_registration.studio_filing_reason(error, reading=True)
            unavailable.append(_unreadable_studio_item(identity, error) if identity
                               else UnavailableSource("Studio", "The question link could not be read."))
        rows.append(ForYouRow(key, "action", question.item["text"], "", "", "",
                              names.get(question.asker, question.asker), question.item.get("question", ""),
                              "", question.item["since"], "open", "automatic", "",
                              requesters=requesters, requester_reference=question.asker, question_href=href,
                              studio_filing_error=reason,
                              refusal=update_registration.refusal_card(question.item), refusal_episode=episode,
                              filing_failures=0 if href else refused_actions.filing_failures(question, sources=sources)))
    if closed:
        for path, delivery in _refusal_answer_deliveries(closed, sources, unavailable, status).items():
            question = closed[path]
            rows.append(ForYouRow(update_registration.staff_question_source_key(question), "action", question.item["text"],
                                  "", "", "", names.get(question.asker, question.asker), question.item.get("question", ""),
                                  "", question.item["since"], "open", "automatic", "", requester_reference=question.asker,
                                  requesters=requesters, refusal=update_registration.refusal_card(question.item),
                                  refusal_delivery=delivery))
    return rows


def comparison_path(actions: Path, machine: str) -> Path:
    """Keep existing generations. New comparisons must not create the watched action folder."""
    name = f"{machine}-occurrence"
    previous = actions / "cleared-rebuilds" / name
    if previous.is_file():
        return previous
    return actions.with_name(actions.name + "-rebuilds") / name


def source_paths(config: Path | None = None) -> tuple[Path, ...]:
    """Watch the native action sources and the rebuild comparison."""
    config = conf.path(rebuild_row.DEFAULT_CONFIG) if config is None else config
    actions, needs, completed = action_source_paths()
    questions: list[Path] = []
    try:
        _ = _refusal_question_paths(questions, [])
    except OSError:
        pass
    cleared = actions / "cleared-rebuilds"
    occurrences = (comparison_path(actions, machine) for machine in rebuild_row.MACHINES)
    paths = (actions, cleared, *occurrences, needs, completed, config, *questions)
    try:
        cache = rebuild_row.cache_path(config)
        return (*paths, cache, rebuild_row.changes_path(cache))
    except (OSError, ValueError, KeyError):
        return paths


def _open_phase_ids(folder: Path, watch: need.SourceWatch | None) -> list[str]:
    if watch is None:
        return recorder_state.read_open_phase_ids(folder)
    path = folder / recorder_state.STATE_FILENAME
    watch.watch(path)
    try:
        return recorder_state.open_phase_ids(recorder_state.read_state(path))
    except FileNotFoundError:
        if not watch.verified_absence(path):
            raise
        return []


def status_rebuild_reasons(answer: rebuild_row.RebuildAnswer,
                           changes: Mapping[str, rebuild_row.ComparedChanges]) -> dict[str, str]:
    """Read short reasons from the needs and the matched comparison."""
    reasons: dict[str, str] = {}
    for summary in answer.needs:
        for record in reversed(summary.records):
            if words := rebuild_row.short_reason(record["reason"]):
                reasons[record["machine"]] = words
                break
    for machine in answer.compared:
        if machine not in reasons:
            reasons[machine] = rebuild_row.comparison_reason(
                changes.get(machine), configured_subject=answer.configured_subject, compact=True)
    return reasons


_actions_lock = Lock()
_confirmed_open_actions: dict[Path, int] = {}
_requests_lock = Lock()
_confirmed_requests: dict[Path, rebuild_row.OpenRebuildNeeds] = {}


def complete_github_actions(store: ActionStore, records: tuple[UserAction, ...]) -> tuple[UserAction, ...]:
    """Close GitHub cards with a warm observation taken after filing."""
    now = datetime.now(timezone.utc)
    completed: dict[str, UserAction] = {}
    for record in records:
        if record.status != "open" or not record.created_at or action_card_kind(record) is not GITHUB_ACCESS_CARD:
            continue
        filed = datetime.fromisoformat(record.created_at)
        if not github_unlock.has_warm_observation_after(record.machine, filed, now=now):
            continue
        try:
            completed[record.key] = store.mark_done(record.key, evidence="The GitHub access check passed.")
        except (OSError, ActionStoreError) as error:
            print(f"review-links GitHub action {record.key}: {error}", file=sys.stderr)
    return tuple(completed.get(record.key, record) for record in records)


def _read_actions(watch: need.SourceWatch | None, unavailable: list[UnavailableSource],
                  skipped_action: Callable[[Path, Exception], None] | None = None, *, for_console: bool = False,
                  read_only: bool = False,
                  ) -> tuple[tuple[UserAction, ...], CountPartRead[int]]:
    try:
        store = ActionStore()
    except (OSError, ValueError) as error:
        unavailable.append(UnavailableSource("actions", str(error)))
        return (), MissingCountPart()
    skipped: list[Path] = []

    def skip_action(path: Path, error: Exception) -> None:
        skipped.append(path)
        unavailable.append(UnavailableSource(f"action {path.name}", str(error), partial=True))
        if skipped_action is not None:
            skipped_action(path, error)

    with (nullcontext() if read_only else _actions_lock):
        folder = store.folder.absolute()
        source_watch = watch.watch if watch is not None else None
        try:
            if for_console:
                records = store.list(watch=source_watch, skipped=skip_action, allow_invalid_created_at=True)
            elif skipped_action is not None:
                records = store.list(watch=source_watch, skipped=skip_action)
            else:
                records = store.list() if source_watch is None else store.list(watch=source_watch)
        except (OSError, ValueError, RecursionError) as error:
            unavailable.append(UnavailableSource("actions", str(error)))
            if not read_only and folder in _confirmed_open_actions:
                return (), KeptCountPart(_confirmed_open_actions[folder])
            return (), MissingCountPart()
        # The retained count requires valid creation times.
        confirm_count = not for_console or all(record.created_at for record in records)
        if for_console and not read_only:
            records = complete_github_actions(store, records)
        records = tuple(record for record in records if not record.dedupe_key.startswith("permission-refusals:"))
        count = sum(record.status == "open" for record in records)
        if skipped:
            # A skipped action file can hold an open action, so the count is a partial count.
            return records, ReadableCountPart(count)
        if confirm_count and not read_only:
            _confirmed_open_actions[folder] = count
        return records, CurrentCountPart(count)


def _read_rebuild_requests(needs: rebuild_row.RebuildNeedsRead, names: Mapping[str, str],
                           waiting_work: Callable[[str], str], unavailable: list[UnavailableSource], *, read_only: bool
                           ) -> tuple[tuple[RebuildRequest, ...], CountPartRead[frozenset[str]], rebuild_row.OpenRebuildNeeds]:
    folder = need.needs_folder().absolute()
    if isinstance(needs, tuple):
        summaries = needs
    elif isinstance(needs, rebuild_row.PartialRebuildNeeds):
        unavailable.append(UnavailableSource("rebuild needs", needs.reason, partial=True))
        summaries = needs.summaries
    else:
        reason = (needs.reason if isinstance(needs, rebuild_row.RebuildNeedsUnavailable)
                  else "The open rebuild records have not been read.")
        unavailable.append(UnavailableSource("rebuild needs", reason))
        if read_only or folder not in _confirmed_requests:
            return (), MissingCountPart(), ()
        summaries = _confirmed_requests[folder]

    pending: list[RebuildRequest] = []
    invalid = False
    for summary in summaries:
        for record in summary.records:
            try:
                pending.append(_request(record, names, waiting_work))
            except (OSError, ValueError, KeyError, TypeError) as error:
                unavailable.append(UnavailableSource("rebuild needs", str(error), partial=True))
                invalid = True
    machines = frozenset(request.machine for request in pending)
    if invalid or isinstance(needs, rebuild_row.PartialRebuildNeeds):
        return tuple(pending), ReadableCountPart(machines), summaries
    if isinstance(needs, tuple):
        if not read_only:
            _confirmed_requests[folder] = needs
        return tuple(pending), CurrentCountPart(machines), summaries
    return tuple(pending), KeptCountPart(machines), summaries


def _compared_machines(answer: rebuild_row.RebuildAnswer) -> AvailableCountPart[set[str]]:
    """Count the machines that need a rebuild from the saved comparison."""
    comparisons = {machine: rebuild_row.machine_rebuild_need(answer, machine) for machine in rebuild_row.MACHINES}
    compared = {machine for machine, comparison in comparisons.items() if comparison.needed}
    evidence = {comparison.evidence for comparison in comparisons.values()}
    if rebuild_row.ComparisonEvidence.UNKNOWN in evidence:
        return ReadableCountPart(compared)
    if (answer.refresh_due or not isinstance(answer.expected, rebuild_row.ExpectedSystems)
            or rebuild_row.ComparisonEvidence.SAVED in evidence):
        return KeptCountPart(compared)
    return CurrentCountPart(compared)


def rebuild_occurrence(machine: str, records: tuple[need.NeedRecord, ...]) -> str:
    """Identify the rebuild card from the native request records."""
    facts = json.dumps(sorted((record["id"], record["created_at"]) for record in records))
    return f"rebuild/{machine}/{hashlib.sha256(facts.encode()).hexdigest()}"


@dataclass(frozen=True)
class RebuildOccurrence:
    card_id: str
    found_at: str = ""


def comparison_occurrence(machine: str, expected_path: str, *, closed: bool, read_only: bool,
                          watch: need.SourceWatch | None = None) -> RebuildOccurrence:
    """Keep the first detection time with the comparison card until the need ends."""
    generation = comparison_path(ActionStore().folder, machine)

    def current() -> tuple[str, RebuildOccurrence]:
        try:
            saved = generation.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            saved = rebuild_occurrence(machine, ())
        # The first line alone gives the generation in older records and after closure.
        stamp, _, detection = saved.partition("\n")
        digest = hashlib.sha256(json.dumps((stamp, expected_path)).encode()).hexdigest()
        card_id = f"rebuild/{machine}/{digest}"
        previous, _, found_at = detection.partition("\n")
        if closed and previous:
            return stamp, RebuildOccurrence(previous, found_at)
        return stamp, RebuildOccurrence(card_id, found_at if previous == card_id else "")

    if read_only:
        if watch is not None:
            watch.watch(generation)
        return current()[1]

    def needs_save(card: RebuildOccurrence) -> bool:
        if not closed:
            return not card.found_at
        if card.found_at:
            return True
        receipt = rebuild_clear_path(card.card_id)
        return receipt is not None and receipt.is_file()

    # Avoid a lock file for an idle machine. A page can reuse an open card without a lock.
    if closed or watch is None:
        _, card = current()
        if not needs_save(card):
            if watch is not None:
                watch.watch(generation)
            return card

    generation.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(generation.with_suffix(".lock")):
        stamp, card = current()
        if needs_save(card):
            if closed:
                atomic_file.write_text_atomic(generation, card.card_id + "\n", new_file_mode=0o600)
                card = RebuildOccurrence(card.card_id)
            else:
                found_at = datetime.now(timezone.utc).isoformat()
                atomic_file.write_text_atomic(generation, f"{stamp}\n{card.card_id}\n{found_at}\n", new_file_mode=0o600)
                card = RebuildOccurrence(card.card_id, found_at)
        # Record the version that the status line uses before another writer can change it.
        if watch is not None:
            watch.watch(generation)
        return card


def read(config: Path | None = None, *,
         rebuild: rebuild_row.RebuildAnswer | None = None, members: staff.StaffSnapshot | None = None,
         include_running_revision: bool = True, include_status_reasons: bool = False,
         watch: need.SourceWatch | None = None,
         skipped_action: Callable[[Path, Exception], None] | None = None, for_console: bool = False,
         delivery_status: DeliveryStatus | None = None,
         read_only: bool = False,
         question_headers_only: bool = False,
         ) -> ForYouSnapshot:
    """Read both stores and the comparison cache."""
    config = conf.path(rebuild_row.DEFAULT_CONFIG) if config is None else config
    unavailable: list[UnavailableSource] = []
    names: dict[str, str] = {}
    members_by_reference: dict[str, staff.StaffRow] = {}
    try:
        if watch is not None and members is None:
            watch.watch(staff.record_path())
        if members is None:
            members = staff.local_snapshot() if read_only else staff.snapshot()
        for member in members.rows:
            names[str(member.id)] = member.name
            members_by_reference[str(member.id)] = member
            if member.current_session:
                names[member.current_session] = member.name
                members_by_reference[member.current_session] = member
    except (OSError, ValueError, RecursionError) as error:
        members = staff.StaffSnapshot(())
        unavailable.append(UnavailableSource("staff", str(error)))

    work_by_reference: dict[str, str] = {}

    def waiting_work(reference: str) -> str:
        if not reference:
            return "Not recorded"
        if reference in work_by_reference:
            return work_by_reference[reference]
        name, work = names.get(reference, reference), "Not recorded"
        member = members_by_reference.get(reference)
        if member is not None:
            holder = member
            if member.kind == "worker" and isinstance(member.parent, staff.ReportsTo):
                holder = members_by_reference.get(str(member.parent.id), member)
            if isinstance(holder.run, staff.OpenRun):
                try:
                    work = ", ".join(_open_phase_ids(holder.run.path, watch)) or "Not recorded"
                except (OSError, ValueError, RecursionError) as error:
                    unavailable.append(UnavailableSource(f"staff work {reference}", str(error)))
        work_by_reference[reference] = f"{name}: {work}"
        return work_by_reference[reference]

    records, actions_count = _read_actions(watch, unavailable, skipped_action,
                                          for_console=for_console, read_only=read_only)
    senders = Requesters(members) if for_console and include_running_revision else None
    rows = [action_row(record, names.get(record.requested_by, record.requested_by), requesters=senders)
            for record in records]
    sources: list[Path] = []
    refusal_failures: list[UnavailableSource] = []
    refusal_rows = _refusal_question_rows(names, sources, refusal_failures, delivery_status,
                                         requesters=senders, question_headers_only=question_headers_only)
    unavailable.extend(refusal_failures)
    if watch is not None:
        for path in sources:
            watch.watch(path)
    rows.extend(refusal_rows)

    with (nullcontext() if read_only else _requests_lock):
        try:
            answer = rebuild if rebuild is not None else rebuild_row.read(config, watch=watch, read_only=read_only)
        except (OSError, ValueError, TypeError, RecursionError) as error:
            answer = rebuild_row.RebuildAnswer((), True, needs=rebuild_row.RebuildNeedsUnavailable(str(error)))
        pending, requests_count, needs = _read_rebuild_requests(answer.needs, names, waiting_work, unavailable,
                                                                read_only=read_only)
    compared_count = _compared_machines(answer)
    if watch is not None and not read_only:
        _watch_completed_requests(watch)

    compared = compared_count.value
    working_directories: dict[str, str] = {}
    values: Mapping[str, str]
    try:
        values = rebuild_row.config_values(config)
    except (OSError, ValueError) as error:
        # Without its configuration the comparison has no source, so the count is unknown.
        values = {}
        unavailable.append(UnavailableSource("rebuild comparison", str(error)))
    for machine in rebuild_row.MACHINES:
        directory = values.get(f"rebuild.cwd.{machine}", "")
        if Path(directory).is_absolute() or directory.startswith("~/"):
            working_directories[machine] = directory

    machines = {request.machine for request in pending} | compared
    records_by_machine = {summary.newest["machine"]: summary.records for summary in needs}
    occurrences: dict[str, RebuildOccurrence] = {}
    cleared: set[str] = set()
    for machine in rebuild_row.MACHINES:
        if machine in records_by_machine:
            occurrences[machine] = RebuildOccurrence(rebuild_occurrence(machine, records_by_machine[machine]))
        else:
            comparison = rebuild_row.machine_rebuild_need(answer, machine)
            closed = (not read_only and isinstance(requests_count, CurrentCountPart)
                      and comparison.evidence is rebuild_row.ComparisonEvidence.CURRENT and not comparison.needed)
            if machine not in machines and not closed:
                continue
            expected_path = answer.current_expected_path(machine)
            if not expected_path and (saved := answer.evaluated_system_paths.get(machine)) is not None:
                expected_path = saved.path
            try:
                occurrences[machine] = comparison_occurrence(machine, expected_path, closed=closed,
                                                             read_only=read_only, watch=watch)
            except (OSError, ValueError) as error:
                unavailable.append(UnavailableSource("rebuild card IDs", str(error), partial=True))
                continue
        try:
            receipt = rebuild_clear_path(occurrences[machine].card_id)
        except (OSError, ValueError) as error:
            unavailable.append(UnavailableSource("rebuild card IDs", str(error), partial=True))
            continue
        if receipt is not None:
            if watch is not None:
                watch.watch(receipt)
            if receipt.is_file():
                cleared.add(machine)
    cleared &= machines
    machines -= cleared
    compared = compared - cleared
    changes: dict[str, rebuild_row.ComparedChanges] = {}
    if (include_running_revision and machines) or (include_status_reasons and compared):
        try:
            changes = dict(rebuild_row.read_compared_changes(config, answer, watch=watch))
        except (OSError, ValueError, KeyError, TypeError) as error:
            unavailable.append(UnavailableSource("rebuild results", str(error), partial=True))
    visible_machines = tuple(machine for machine in rebuild_row.MACHINES if machine in machines)
    compared_machines = tuple(machine for machine in rebuild_row.MACHINES if machine in compared)
    visible_needs = tuple(summary for summary in needs if summary.newest["machine"] in machines)
    visible_answer = replace(answer, compared=compared_machines, needs=visible_needs)
    rebuild_reasons = status_rebuild_reasons(visible_answer, changes) if include_status_reasons else {}
    for machine in sorted(machines):
        occurrence = occurrences.get(machine, RebuildOccurrence(""))
        active = tuple(sorted((request for request in pending if request.machine == machine),
                              key=lambda request: need.request_time(request.created_at)))
        requesters = {request.requester_reference for request in active if request.requester_reference}
        change = changes.get(machine)
        reason = (rebuild_row.changes_for_display(visible_answer, machine, change, records_by_machine.get(machine, ())).text()
                  if include_running_revision else "")
        comparison_current = (not answer.comparison_cache_stale and machine not in answer.unavailable_observed_needs
                              and bool(answer.current_expected_path(machine)))
        running_revision = change.active_revision if include_running_revision and comparison_current and change else ""
        rows.append(ForYouRow(
            f"rebuild/{machine}", "rebuild", f"Rebuild {machine}", "rebuild", machine, working_directories.get(machine, ""),
            ", ".join(dict.fromkeys(request.requested_by for request in active if request.requested_by)),
            reason, "; ".join(dict.fromkeys(request.waits for request in active)) or "Not recorded",
            active[0].created_at if active else occurrence.found_at, "open", "automatic", "", active,
            requester_reference=next(iter(requesters)) if len(requesters) == 1 else "",
            requesters=senders, running_revision=running_revision, card_kind=REBUILD_CARD,
            occurrence=occurrence.card_id))
    uses_retained_store_count = isinstance(actions_count, KeptCountPart) or isinstance(requests_count, KeptCountPart)
    count = _open_count(actions_count, requests_count, compared_count)
    if not isinstance(count, UnavailableOpenCount):
        count = replace(count, value=count.value - len(cleared) + len(refusal_rows))
        if any(failure.partial for failure in refusal_failures):
            parts = count.affected_parts if isinstance(count, PartialOpenCount) else (
                count.kept_parts if isinstance(count, StaleOpenCount) else ())
            count = PartialOpenCount(count.value, (*parts, ForYouCountPart.REFUSAL_QUESTIONS))
    return ForYouSnapshot(tuple(rows), tuple(unavailable), visible_machines, answer.refresh_due,
                          answer.comparison_deadline, rebuild_reasons, count, members=members,
                          uses_retained_store_count=uses_retained_store_count)


def read_for_console(*, include_running_revision: bool = False,
                     delivery_status: DeliveryStatus | None = None) -> ForYouSnapshot:
    """Read the cards and count for the console. Skip unreadable action records."""
    return read(include_running_revision=include_running_revision, for_console=True, delivery_status=delivery_status)


def read_for_status_line(config: Path | None = None, *,
                         rebuild: rebuild_row.RebuildAnswer | None = None, include_reasons: bool = False,
                         watch: need.SourceWatch | None = None, members: staff.StaffSnapshot | None = None,
                         read_only: bool = False) -> ForYouSnapshot:
    """Keep rebuild reasons when the action count is unavailable."""
    config = conf.path(rebuild_row.DEFAULT_CONFIG) if config is None else config
    try:
        return read(config, rebuild=rebuild, members=members, include_running_revision=False,
                    include_status_reasons=include_reasons, watch=watch, read_only=read_only)
    except RecursionError as error:
        answer = rebuild if rebuild is not None else rebuild_row.read(config, watch=watch, read_only=read_only)
        changes = rebuild_row.read_compared_changes(config, answer, watch=watch) if include_reasons and answer.compared else {}
        reasons = status_rebuild_reasons(answer, changes) if include_reasons else {}
        return ForYouSnapshot((), (UnavailableSource("For you", str(error)),), answer.machines, answer.refresh_due,
                              answer.comparison_deadline, reasons)


def global_action_count(rebuild: rebuild_row.RebuildAnswer | None = None) -> str:
    """Return a complete action count or an explicit unavailable result."""
    try:
        snapshot = read(rebuild=rebuild, include_running_revision=False)
        count = snapshot.count_with_current_stores()
    except (OSError, ValueError):
        return "unavailable"
    return str(count.value) if isinstance(count, KnownOpenCount) else "unavailable"


@dataclass(frozen=True)
class ConsoleAddress:
    host: str
    port: int


def console_address() -> ConsoleAddress:
    """Use the host override or the Tailscale address of the console host, with the server port."""
    host = os.environ.get("REVIEW_LINKS_HOST")
    if not host:
        peer = conf.read_or_repository("console").text("for_you.host")
        address = subprocess.check_output(
            tailscale.argv("ip", "-4", peer), text=True, stderr=subprocess.DEVNULL, timeout=2)
        host = str(IPv4Address(address.strip()))
    return ConsoleAddress(host, conf.read_or_repository("review_links").whole("server_port"))


def _console_count_payload() -> dict[str, object]:
    """Read the count view from the console host."""
    try:
        address = console_address()
        connection = HTTPConnection(address.host, address.port, timeout=2)
        try:
            connection.request("GET", "/console/for-you.json?view=count")
            response = connection.getresponse()
            if response.status != 200:
                return {}
            payload = cast(object, json.loads(response.read()))
        finally:
            connection.close()
    except (HTTPException, OSError, ValueError, subprocess.SubprocessError):
        return {}
    return cast(dict[str, object], payload) if isinstance(payload, dict) else {}


def console_action_count() -> str:
    """Read the global count from the console host."""
    fields = _console_count_payload()
    count = fields.get("count")
    return str(count) if fields.get("available") is True and type(count) is int and count >= 0 else "unavailable"


def console_status_line_actions() -> StatusLineActions:
    """Read the rebuild machines, reasons, and other count from the console host."""
    fields = _console_count_payload()
    machines = fields.get("rebuild_machines")
    supplied = cast(list[object], machines) if isinstance(machines, list) else []
    rebuilds = tuple(machine for machine in rebuild_row.MACHINES if machine in supplied)
    reasons: dict[str, str] = {}
    supplied_reasons = fields.get("rebuild_reasons")
    if isinstance(supplied_reasons, dict):
        recorded = cast(dict[str, object], supplied_reasons)
        for machine in rebuilds:
            reason = recorded.get(machine)
            if isinstance(reason, str) and reason.strip():
                reasons[machine] = rebuild_row.short_reason(reason)
    partial = fields.get("partial") is True
    if fields.get("available") is True or partial:
        if "other_count" not in fields and "rebuild_machines" not in fields:
            count = fields.get("count")
        else:
            count = fields.get("other_count")
        if type(count) is int and count >= 0:
            return StatusLineActions(rebuilds, count, partial=partial, rebuild_reasons=reasons)
    return StatusLineActions(rebuilds, rebuild_reasons=reasons)


def action_count(source: str, rebuild: rebuild_row.RebuildAnswer | None = None) -> str:
    """Read the action count from its selected source."""
    return console_action_count() if source == "--for-you-console" else global_action_count(rebuild)
