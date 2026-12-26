"""Store the facts that belong only to a record on a List item."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from scripts.production.list_destination import ListDestination

from scripts.production import staff


class ListFilingRoute(TypedDict):
    keeper: staff.StaffId
    owner: staff.StaffId
    producer: staff.StaffId
    unit: str
    source: str
    unit_id: NotRequired[staff.StaffId]
    author: NotRequired[staff.StaffId]


@dataclass(frozen=True)
class NoListFiling:
    """This request has no List row to write or skip."""


class InvestigationDetails(TypedDict):
    waiting_why: str
    review_submission: NotRequired[dict[str, object]]


class ProposalDetails(TypedDict):
    """Keep proposal fields under the report key. The List item supplies the state and the report supplies the words."""
    fields: dict[str, list[str]]
    requested_path: NotRequired[str]
    draft_digest: NotRequired[str]
    review_submission: NotRequired[dict[str, object]]
    waiting_why: NotRequired[str]
    improvement: NotRequired[bool]


class EfficiencyDetails(TypedDict):
    night: str
    scope: str
    kind: str
    gain: str
    source_unit: str
    source_report: str
    line: NotRequired[str]
    deferred: NotRequired[str]
    waiting_why: NotRequired[str]
    review_mark: NotRequired[str]


class ChangeVerdict(TypedDict):
    words: str
    date: str


class ChangeValidation(TypedDict, total=False):
    attempt: str
    state: str
    feedback: str
    recipients: list[str]
    waiting_why: str
    handed_at: str
    completed_validation: str
    result: str


class ChangeDetails(TypedDict):
    entry: NotRequired[int]
    merge: str
    live: str
    check: str
    image: str
    production: str
    producer: str
    from_record: bool
    request: str
    listing: str
    urgency: str
    merged: NotRequired[str]
    mac_build: NotRequired[str]
    kind: NotRequired[str]
    verdict: NotRequired[ChangeVerdict]
    earlier_verdicts: NotRequired[list[ChangeVerdict]]
    earlier_validations: NotRequired[list[ChangeValidation]]
    routing_producer: NotRequired[str]
    saved_blank_fields: NotRequired[str]
    live_at: NotRequired[str]
    validation: NotRequired[ChangeValidation]
    feedback_ids: NotRequired[list[str]]
    withdrawn: NotRequired[bool]


type RecordDetails = dict[str, ChangeDetails | EfficiencyDetails | ProposalDetails | InvestigationDetails | dict[str, object]]


def investigation_details(details: RecordDetails, key: str) -> InvestigationDetails:
    return cast(InvestigationDetails, details[key])


def decode(text: str) -> RecordDetails:
    return cast(RecordDetails, json.loads(text)) if text else {}


def encode(details: RecordDetails) -> str:
    return json.dumps(details, ensure_ascii=False)


@dataclass(frozen=True)
class ReservedRecord:
    destination: ListDestination
    details: RecordDetails


def list_path(path: Path) -> bool:
    return path.parent.name == "list" and path.stem.startswith("L")


def command_reservation(owner: staff.StaffId, title: str, words: str, reason: str, *,
                        family: str = "investigations") -> Path:
    from scripts.production import record_store

    request = json.dumps([owner, title.strip(), words, reason]).encode()
    return record_store.state_root() / f"pending-{family}" / hashlib.sha256(request).hexdigest()
