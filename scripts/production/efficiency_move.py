"""Move nightly findings and their Review messages to the List."""
from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs

from scripts.nightly_review import candidates
from scripts.production import list_exchange, new_records, obsolete_records, proposal_issue, proposal_move
from scripts.production import record_store, staff, the_list
from scripts.production.list_records import ListItem, ListReport, ReportKind
from scripts.review_links import change_page, decision_items, efficiency_reviews, review_link, send_hold

MOVED_FIELDS = frozenset(("record_details", "filed_exchanges"))
NEW = "new"


@dataclass(frozen=True)
class Finding:
    key: str
    details: new_records.EfficiencyDetails
    messages: tuple[list_exchange.FiledExchange, ...]


type Findings = tuple[Finding, ...]


def ledger() -> Path:
    return candidates.state_root() / "ledger.md"


def checksums() -> dict[str, str]:
    source = ledger()
    review = efficiency_reviews.path(source)
    return {str(path): sha256(path.read_bytes()).hexdigest() if path.is_file() else "absent"
            for path in (source, review)}


def records() -> Iterable[tuple[str, Path, bool]]:
    path = ledger()
    if not path.is_file():
        return
    for index, line in enumerate(path.read_text().splitlines()):
        if line.startswith("- "):
            result = efficiency_reviews.split_efficiency_line(line)[2]
            yield f"efficiency/{path}/{index}", path, result.startswith(("proposed", "deferred"))


def _source(key: str, path: Path) -> tuple[str, efficiency_reviews.StoredReview]:
    index = int(key.rpartition("/")[2])
    lines = path.read_text().splitlines()
    if index >= len(lines):
        raise ValueError(f"{key}: missing ledger line")
    reviews = efficiency_reviews.stored_reviews(efficiency_reviews.path(path))
    return lines[index], cast(efficiency_reviews.StoredReview, reviews.get(f"E{index + 1}", {"log": []}))


def digest(key: str, path: Path) -> str:
    return sha256(json.dumps(_source(key, path), sort_keys=True).encode()).hexdigest()


def group(has_item: bool, is_open: bool) -> str:
    if has_item:
        return "has an item"
    return "new item" if is_open else "stored"


def read(row: proposal_move.ProposalSource) -> Findings:
    key, path = row["key"], Path(row["path"])
    line, review = _source(key, path)
    if sha256(json.dumps((line, review), sort_keys=True).encode()).hexdigest() != row["digest"]:
        raise ValueError(f"{key}: the source digest changed")
    candidate = candidates.ledger_candidate(line)
    details = new_records.EfficiencyDetails(night=candidate.night, scope=candidate.scope,
        kind=candidate.kind or "proposal", gain=candidate.gain_text, source_unit=candidate.by,
        source_report="", line=line)
    if candidate.state.startswith("deferred"):
        details["deferred"] = "deferred"
    if "mark" in review:
        details["review_mark"] = review["mark"]
    if reason := review.get("waiting_why"):
        details["waiting_why"] = reason
    messages: list[list_exchange.FiledExchange] = []
    for event in review["log"]:
        words = event["words"]
        if re.fullmatch(r"moved to List item [1-9][0-9]*", words):
            continue
        if words.partition(":")[0] not in ("Waiting reason", "Deferred", "Decline"):
            raise ValueError(f"{key}: Unknown efficiency event {words}")
        stamp = event.get("time", "")
        asked = datetime.fromisoformat(stamp) if stamp else list_exchange.TimeNotRecorded.ABSENT
        messages.append(proposal_issue.proposal_message(key, len(messages) + 1, event["who"], words, asked))
    return (Finding(key, details, tuple(messages)),)


def _merge(item: ListItem, findings: Findings) -> ListItem:
    history = list(item.filed_exchanges)
    details = item.record_details.copy()
    for finding in findings:
        details[finding.key] = finding.details
        proposal_move.merge_messages(history, finding.key, finding.messages)
    return replace(item, record_details=details, filed_exchanges=tuple(history))


def compare(item: ListItem, findings: Findings) -> bool:
    return _merge(item, findings) == item


def join(first: Findings, second: Findings) -> Findings:
    return first + second


def save(keeper: staff.StaffId, identity: str, findings: Findings) -> None:
    the_list.save_proposal(keeper, identity, lambda item: _merge(item, findings), in_move=True)


def prepare_new(keeper: staff.StaffId, row: proposal_move.ProposalSource
                ) -> tuple[str, record_store.RecordText, Callable[[], None]]:
    finding, = read(row)
    owner = decision_items.efficiency_owner(Path(row["path"]), staff.snapshot())
    head = efficiency_reviews.split_efficiency_line(finding.details.get("line", ""))[0]
    title = efficiency_reviews.efficiency_words(head)
    report = ListReport(ReportKind.EFFICIENCY, finding.key, title)
    return the_list.prepare_efficiency_item(keeper, owner, report, finding.details, finding.messages)


def describe(findings: Findings) -> str:
    return ", ".join(f"{finding.key}, {len(finding.messages)} messages" for finding in findings)


def verify(row: proposal_move.ProposalSource, original: ListItem, item: ListItem) -> bool:
    expected = _merge(original, read(row))
    return all(getattr(item, name) == getattr(expected, name) for name in MOVED_FIELDS)


def change_source(planned: proposal_move.ProposalSource) -> None:
    path = Path(planned["path"])
    lines = path.read_text().splitlines(keepends=True)
    index = int(planned["key"].rpartition("/")[2])
    lines[index] = lines[index].rstrip() + " changed\n"
    _ = path.write_text("".join(lines))


change_history = proposal_move.change_history


def saved_sends(known: obsolete_records.OldRecords) -> Iterable[str]:
    ledgers = {entry.path for entry in known.sources.values() if entry.kind == "efficiency"} | {ledger()}
    paths = {source: path for path in ledgers for source in (path, efficiency_reviews.path(path))}
    status = change_page.DeliveryStatus(review_link.review_root())
    for path in status.read_view().paths:
        slots = cast(change_page.StoredDeliverySlots, json.loads(path.read_bytes()))
        if not (message := slots.get("review_message")):
            continue
        source = Path(message["source"])
        row = message.get("row", source.stem)
        if change_page.ReviewMessagePage(source, source.parent, (row,), "", message).delivery_confirmed():
            continue
        keys = [row, message["source"]]
        if reply := message.get("scoped_reply"):
            keys.append(reply["key"])
        if source in paths and (match := candidates.EFFICIENCY_ID.match(row)):
            keys.append(f"efficiency/{paths[source]}/{int(match['number']) - 1}")
        yield from dict.fromkeys(key for key in keys if key.startswith("efficiency/"))
    for path in (status.root / send_hold.HOLD_FOLDER).glob("*.json"):
        hold = cast(send_hold.HoldFile, json.loads(path.read_bytes()))
        if hold["state"] == "pending" or hold["state"] == "applying":
            fields = parse_qs(base64.b64decode(hold["body"]).decode())
            for name in ("row", "key", "card"):
                yield from (key for key in fields.get(name, []) if key.startswith("efficiency/"))
