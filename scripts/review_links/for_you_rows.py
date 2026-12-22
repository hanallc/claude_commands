"""Describe For you cards and their displayed requests."""
from __future__ import annotations

import re
from dataclasses import InitVar, dataclass, field
from datetime import datetime, tzinfo
from functools import cached_property
from typing import TYPE_CHECKING, Literal
from urllib.parse import parse_qs, urlsplit

from scripts.for_you.action import SERVICE_REQUESTER_KEYS, ActionListItem, NoActionListItem, WordDecision
from scripts.lib import conf
from scripts.production import staff
from scripts.rebuild import need
from scripts.review_links import item_links, page_frame

if TYPE_CHECKING:
    from scripts.production.producer_map import ProducerMapSnapshot
    from scripts.production.update_registration import RefusalCard, StudioFilingReason
    from scripts.review_links.refusal_answer_index import RefusalAnswerDelivery


@dataclass(frozen=True)
class RebuildRequest:
    """One open rebuild request with its requester and reason."""

    machine: str
    reason: str
    requested_by: str
    concerns: str
    created_at: str
    waits: str
    requester_reference: str


@dataclass(frozen=True)
class CardKind:
    """Define how one kind of card closes and where the user acts."""

    check: str = ""
    direction: str = ""

    def close_line(self, machine: str) -> str:
        if not self.check:
            return "You clear this card when it is done."
        return "Closes by itself when " + self.check.format(where=machine_location(machine)) + "."


MANUAL_CARD = CardKind()
GITHUB_ACCESS_CARD = CardKind("GitHub access works {where}")
AWS_PRICE_CARD = CardKind("AWS price reads work {where}")
REBUILD_CARD = CardKind("the new build runs {where}")


def machine_location(machine: str) -> str:
    return "on the Mac" if machine == "mac" else f"on {machine}"


@dataclass(frozen=True)
class ActionRequesterName:
    """Keep the staff name and role shown on the action card."""

    id: staff.StaffId
    kind: staff.Kind
    name: str


def requester_chain(requester: staff.StaffRow, members: staff.StaffSnapshot, *,
                    producers: ProducerMapSnapshot | None = None) -> tuple[ActionRequesterName, ...]:
    """Start a worker's action card at its unit."""
    holder = requester
    if requester.kind == "worker":
        from scripts.production import investigation

        unit = next((member for identity in investigation.owner_chain(requester.id, members)
                     if (member := members.by_id(identity)) is not None and member.kind == "unit"), None)
        if unit is None:
            return ()
        holder = unit
    chain = [holder]
    if holder.kind in ("unit", "showrunner"):
        from scripts.production import producer_map

        showrunner = producer_map.showrunner_of(holder, members)
        if showrunner.id != holder.id:
            chain.append(showrunner)
        try:
            snapshot = producer_map.read_rows() if producers is None else producers
            producer = snapshot.producer_for(holder.id, members)
        except (OSError, conf.Unusable):
            pass
        else:
            if isinstance(producer, producer_map.MappedProducer):
                chain.append(producer.producer)
    return tuple(ActionRequesterName(member.id, member.kind, member.name) for member in chain)


@dataclass(frozen=True)
class Requesters:
    """Share the staff snapshot and one producer map across the page."""

    members: staff.StaffSnapshot

    @cached_property
    def producers(self) -> ProducerMapSnapshot:
        from scripts.production import producer_map

        try:
            return producer_map.read_rows()
        except (OSError, conf.Unusable):
            return producer_map.ProducerMapSnapshot({})

    def resolve(self, reference: str, label: str) -> tuple[ActionRequesterName | str, ...]:
        if reference not in SERVICE_REQUESTER_KEYS:
            member = self.members.resolve_member_reference(reference)
            if isinstance(member, staff.StaffRow):
                chain = requester_chain(member, self.members, producers=self.producers)
                if chain:
                    return chain
        return (label or "Not recorded",)


def _question_target(row: ForYouRow) -> item_links.ItemLinkTarget | None:
    """Use the same Studio destination for the controls and the item number."""
    address = urlsplit(row.question_href)
    if not (address.netloc or address.scheme) and address.path in ("/console/list.html", page_frame.STUDIO_PAGE_PATH):
        item = parse_qs(address.fragment).get("item", [""])[0]
        keeper, separator, number = item.partition("/")
        if not separator:
            parts = row.key.split("/", 3)
            if len(parts) == 4 and parts[0] == "list-go" and parts[2] == item:
                keeper, number = parts[1:3]
            else:
                keeper = ""
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", keeper) and re.fullmatch(r"L[1-9][0-9]*", number):
            return item_links.ItemLinkTarget(keeper, int(number[1:]), row.title, closed=False)
    return None


@dataclass(frozen=True)
class NoRefusalAnswerDelivery:
    """The card has no active Studio answer delivery."""


@dataclass(frozen=True)
class ForYouRow:
    """One action card or one machine card with its open rebuild requests."""

    key: str
    kind: Literal["rebuild", "action"]
    title: str
    command: str
    machine: str
    cwd: str
    requested_by: str
    reason: str
    waits: str
    created_at: str
    status: Literal["open", "done", "withdrawn", "unknown"]
    completion: Literal["manual", "automatic"]
    evidence: str
    requests: tuple[RebuildRequest, ...] = ()
    updated_at: str = ""
    requester_reference: str = ""
    running_revision: str = ""
    card_kind: CardKind = MANUAL_CARD
    occurrence: str = ""
    decision: WordDecision | None = None
    tab: str = ""
    item: ActionListItem | NoActionListItem = NoActionListItem.ABSENT
    requesters: InitVar[Requesters | None] = None
    requester_chain: tuple[ActionRequesterName | str, ...] = field(init=False)
    question_target: item_links.ItemLinkTarget | None = field(init=False)
    question_href: str = ""
    refusal_episode: str = ""
    filing_failures: int = 0
    studio_filing_error: StudioFilingReason | None = field(default=None, kw_only=True)
    refusal: RefusalCard | None = field(default=None, kw_only=True)
    refusal_delivery: RefusalAnswerDelivery | NoRefusalAnswerDelivery = field(
        default=NoRefusalAnswerDelivery(), kw_only=True)

    def __post_init__(self, requesters: Requesters | None) -> None:
        """Resolve the sender and item for all sources. Counts need no staff lookup."""
        target = _question_target(self) if self.question_href else None
        object.__setattr__(self, "question_target", target)
        if target is not None:
            object.__setattr__(self, "item", ActionListItem(target.number))
        elif match := re.fullmatch(r"question/[^/]+/L([1-9][0-9]*)[.]md", self.key):
            object.__setattr__(self, "item", ActionListItem(int(match[1])))
        references = {request.requester_reference or request.requested_by: request.requested_by
                      for request in self.requests if request.requested_by}
        if not references:
            label = self.requested_by or ("Found by the system check" if self.kind == "rebuild" and not self.requests else "")
            references[self.requester_reference or self.requested_by] = label
        senders: list[ActionRequesterName | str] = []
        if requesters is not None:
            for reference, label in references.items():
                senders.extend(requesters.resolve(reference, label))
        object.__setattr__(self, "requester_chain", tuple(senders))

    @property
    def is_question_card(self) -> bool:
        return bool(self.question_href) or self.key.startswith(("question/", "list-go/"))

    def request_time(self, zone: tzinfo) -> datetime | None:
        """Read the request time. Legacy refusal times use the user's zone."""
        if not self.created_at:
            return None
        try:
            if self.key.startswith("question/"):
                moment = datetime.fromisoformat(self.created_at)
                return moment if moment.tzinfo is not None else moment.replace(tzinfo=zone)
            return need.request_time(self.created_at)
        except ValueError:
            return None

    @property
    def clear_id(self) -> str:
        return self.occurrence or self.key

    @property
    def refusal_close_id(self) -> str:
        return f"close-refusal/{self.key.removeprefix('question/')}/{self.refusal_episode}" if self.refusal_episode else ""
