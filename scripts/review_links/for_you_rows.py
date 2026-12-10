"""Describe For you cards and their displayed requests."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Literal

from scripts.for_you.action import ActionListItem, NoActionListItem, WordDecision
from scripts.production import staff, update_registration
from scripts.rebuild import need

if TYPE_CHECKING:
    from scripts.production.update_registration import RefusalCard, StudioFilingReason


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


@dataclass(frozen=True)
class RefusalAnswerDelivery:
    """A saved answer with an active Studio delivery."""

    error: str | None = None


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
    requester_chain: tuple[ActionRequesterName, ...] = ()
    question_href: str = ""
    studio_filing_error: update_registration.StudioFilingReason = update_registration.StudioFilingReason.NONE
    refusal_episode: str = ""
    filing_failures: int = 0
    studio_filing_error: StudioFilingReason | None = field(default=None, kw_only=True)
    refusal: RefusalCard | None = field(default=None, kw_only=True)
    refusal_delivery: RefusalAnswerDelivery | None = field(default=None, kw_only=True)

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
