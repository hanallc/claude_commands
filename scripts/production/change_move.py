"""Move each change into the history of its List item."""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, fields, replace
from datetime import datetime
from enum import Enum
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from scripts.lib import conf
from scripts.production import change_review as tables, change_routing, list_exchange as ex, list_records as lr
from scripts.production import new_records, staff, the_list
from scripts.production.list_records import ListError, ListItem
from scripts.review_links import answer_sources, change_page, console, list_page, review_events, review_items

MOVED_FIELDS = frozenset(("reviews", "report", "later_reports", "later_report_review_keys", "item_type",
                          "record_details", "conversation", "filed_exchanges", "state", "eta", "eta_kind",
                          "next_step_length"))


@dataclass(frozen=True)
class ChangeRow:
    cells: dict[str, str]
    checksum: str
    pending: bool


def _stamp(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_size, info.st_ctime_ns, info.st_ino


@lru_cache(maxsize=32)
def _table(path: Path, revision: tuple[int, int, int]) -> dict[str, ChangeRow]:
    snapshot = tables.review_snapshot(path)
    owner = path.stem.removeprefix(tables.PREFIX)
    lines: dict[str, bytes] = {}
    for line in snapshot.text.encode().splitlines():
        if line.startswith(b"|"):
            identity = line.split(b"|", 2)[1].strip().decode()
            if identity in lines and identity[:1].isalpha() and identity[1:].isdigit():
                raise ListError(f"{path}: duplicate change {identity}")
            lines[identity] = line
    rows: dict[str, ChangeRow] = {}
    for pending, section in ((True, snapshot.pending), (False, snapshot.reviewed)):
        for cells in section:
            number = cells["#"]
            if number.startswith("change/"):
                continue
            key = owner + "/" + number
            rows[key] = ChangeRow(cells, sha256(lines[number]).hexdigest(),
                                  pending and cells.get("Verdict") != tables.WITHDRAWN)
    if _stamp(path) != revision:
        raise ListError(f"{path} changed during the read.")
    return rows


def records() -> Iterable[tuple[str, Path, bool]]:
    try:
        folder = tables.lists_directory()
    except conf.Unusable:
        folder = Path.home() / "rust/hanadocs/change-review"
    for path in sorted(folder.glob(f"{tables.PREFIX}*.md")):
        for key, row in _table(path, _stamp(path)).items():
            yield key, path, row.pending


def _row(key: str, path: Path) -> ChangeRow:
    try:
        return _table(path, _stamp(path))[key]
    except KeyError:
        raise ListError(f"{path}: missing change {key}") from None


def digest(key: str, path: Path) -> str:
    return _row(key, path).checksum


def source_verdicts() -> dict[str, str]:
    """Read the original verdict cells for the proof before the move."""
    return {key: _row(key, path).cells.get("Verdict", "") for key, path, _ in records()}


def _merge(text: str) -> str:
    match = re.search(r"(?:^|·\s*)([0-9a-f]{7,40})\b", text)
    return match[1] if match else ""


def commands_repo() -> Path:
    return Path.home() / ".claude"


@lru_cache(maxsize=None)
def _parent_item(repo: Path, merge: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%B", merge + "^2"],
                                capture_output=True, text=True)
    except OSError:
        return ""
    if result.returncode:
        return ""
    items = {match[1] for match in re.finditer(r"(?m)^Change-Review-Item:[ \t]*(L\d+)[ \t]*$", result.stdout)}
    if len(items) > 1:
        return ""
    return items.pop() if items else "stored"


def withdrawn_item(key: str, path: Path, linked: bool) -> str:
    """Use the Item cell first. Only an unlinked row needs evidence from Git."""
    cells = _row(key, path).cells
    if cells.get("Verdict") != tables.WITHDRAWN:
        return ""
    if number := cells.get("Item"):
        return "L" + number.removeprefix("L")
    if not linked and (merge := _merge(cells.get("Merged", ""))):
        return _parent_item(commands_repo(), merge)
    return "" if linked else "stored"


@dataclass(frozen=True)
class Publication:
    report: lr.ListReport
    details: new_records.ChangeDetails
    events: tuple[lr.ItemChange, ...]
    exchanges: tuple[ex.FiledExchange, ...]


@dataclass(frozen=True)
class ChangeHistory:
    changes: tuple[Publication, ...]


class HistoryPresent(Enum):
    MATCH = "complete"


@lru_cache(maxsize=8192)
def _delivery(path: Path, revision: tuple[int, int, int]) -> dict[str, object]:
    fields = cast(dict[str, object], json.loads(path.read_bytes()))
    if _stamp(path) != revision:
        raise ListError(f"{path} changed during the read.")
    return fields


def _slots(path: Path, number: str) -> dict[str, object]:
    file = change_routing.delivery_path(change_routing.review_root(), path, number)
    try:
        revision = _stamp(file)
    except FileNotFoundError:
        return {}
    return _delivery(file, revision)


def _details(path: Path, row: dict[str, str], slots: dict[str, object]) -> new_records.ChangeDetails:
    merged = row.get("Merged", "")
    live = merged.partition("·")[0].strip()
    details: new_records.ChangeDetails = {
        "merged": merged, "merge": _merge(merged), "live": live, "listing": path.name,
        "check": row.get("How to check", ""), "image": row.get("Image", ""),
        "production": row.get("Production", ""), "producer": row.get("Producer", ""),
        "request": row.get("Add request", ""), "urgency": row.get("Urgency", ""),
        "mac_build": row.get("On the Mac build", ""), "kind": row.get("Kind", ""),
        "saved_blank_fields": row.get("Saved blank fields", ""), "from_record": True,
        "withdrawn": row.get("Verdict") == tables.WITHDRAWN,
    }
    if re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d", live):
        details["live_at"] = live
    if verdict := row.get("Verdict"):
        details["verdict"] = {"words": verdict, "date": row.get("Date", "")}
    validation = dict(cast(dict[str, object], slots.get("validation") or {}))
    for name in ("waiting_why", "handed_at", "completed_validation"):
        if name in slots:
            validation[name] = slots[name]
    if validation or "validation" in slots:
        details["validation"] = cast(new_records.ChangeValidation, cast(object, validation))
    return details


def _logged_pairs(key: str, path: Path, row: dict[str, str], events: tuple[review_events.ReviewLog, ...],
                  item: ListItem, members: staff.StaffSnapshot) -> dict[str, ex.FiledExchange]:
    """Use the live reader for tagged replies and older pairs without a slot ID."""
    if not any(map(review_events.is_staff_reply, events)):
        return {}
    assignment = change_routing.ChangeAssignment(change_routing.UnroutedChange(""), change_routing.UnavailableProduction(path))
    source = review_items.ChangeSource(path, row, assignment, review_items.decode_change_delivery({}))
    times = review_items.ReviewTimes(events[0].time, events[-1].time)
    owner = staff.StaffId(key.partition("/")[0])
    review = review_items.ReviewItem(key, row["#"], review_items.ReviewType.CHANGE, owner, owner, row["Change"],
                                    review_items.ReviewState.OPEN, times, events, (), source)
    prior = tuple(entry for entry in item.filed_exchanges if entry.source_key == key)
    verifier = answer_sources.ExchangeVerifier(review, ZoneInfo("UTC"), members, prior)
    return {pair.exchange_id: ex.FiledExchange.from_exchange(pair) for pair in verifier.resolve(key, ()).exchanges}


def _exchanges(key: str, path: Path, row: dict[str, str], slots: dict[str, object],
               events: tuple[review_events.ReviewLog, ...], item: ListItem,
               members: staff.StaffSnapshot) -> tuple[ex.FiledExchange, ...]:
    pairs = _logged_pairs(key, path, row, events, item, members)
    earlier = cast(dict[str, str], slots.get("earlier_questions", {}))
    questions = dict(earlier)
    current = cast(dict[str, str], slots.get("question") or {})
    active = current.get("question_id", "")
    if active:
        if active in questions and questions[active] != current["text"]:
            raise ListError(f"{key}: conflicting question for {active}.")
        questions[active] = current["text"]
    for tag, words in questions.items():
        identity = "question:" + tag
        prompts = [event for event in events if event.who == "nate" and event.feedback_request_id == tag
                   and event.words.partition(": ")[0].lower() in ("question", "feedback", "followup")]
        if any(event.words.partition(": ")[2] != words for event in prompts):
            raise ListError(f"{key}: conflicting question for {tag}.")
        if not prompts:
            prompts = [event for event in events if event.who == "nate" and not event.feedback_request_id
                       and event.words.partition(": ")[0].lower() in ("question", "feedback", "followup")
                       and event.words.partition(": ")[2] == words]
        asked = prompts[0].time if len(prompts) == 1 else ex.TimeNotRecorded.ABSENT
        answer: ex.ExchangeAnswer | ex.QuestionWithoutAnswer = ex.QuestionWithoutAnswer.OPEN
        author: staff.StaffId | ex.RecordedAnswerer = ex.UNRECORDED_ANSWERER
        origin: ex.ReplyOrigin = ex.ReplyWithoutEvent.NO_ANSWER
        if tag == active and "answer" in current:
            when = datetime.fromisoformat(str(slots["answered_at"])) if slots.get("answered_at") else ex.TimeNotRecorded.ABSENT
            if slots.get("answered_by"):
                author = ex.resolved_answerer(str(slots["answered_by"]), members)
            origin = ex.ReplyWithoutEvent.SLOT
            for event in events:
                if event.feedback_request_id in (tag, "answer:" + tag) and review_events.is_staff_reply(event):
                    if event.words[8:] != current["answer"]:
                        raise ListError(f"{key}: conflicting reply for {tag}.")
                    origin = ex.TaggedReply(event.feedback_request_id)
                    when = event.time
                    author = ex.resolved_answerer(event.who, members)
            answer = ex.ExchangeAnswer(current["answer"], when, ex.AnswerRead.UNKNOWN)
        elif tag != active:
            answer = ex.QuestionWithoutAnswer.CLOSED
        pair = ex.FiledExchange(ex.Source.SCOPED_REPLY, key, identity, ex.Direction.ANSWER_TO_NATE,
                                words, asked, ex.Nate.USER, author, answer,
                                binding=ex.ExchangeBinding(ex.QuestionSlot(tag), origin))
        if identity in pairs:
            held = replace(item, filed_exchanges=(pairs[identity],))
            pair, = the_list.MovedQuestion((pair,)).merged(held)
        pairs[identity] = pair
    return tuple(pairs.values())


def _event(key: str, event: review_events.ReviewLog) -> lr.ItemChange:
    extra: tuple[tuple[str, object], ...] = (("change", key), ("request", event.feedback_request_id))
    words = event.words
    if "\n" in words or "\r" in words:
        # List notes have one line. Keep the exact text with the event.
        extra += (("words", words),)
        words = " ".join(words.splitlines())
    return lr.ItemChange(event.time, words, event.who, extra_keys=extra)


def read(key: str, path: Path, item: ListItem, members: staff.StaffSnapshot) -> ChangeHistory:
    row = _row(key, path).cells
    slots = _slots(path, row["#"])
    report = lr.ListReport(lr.ReportKind.CHANGE, key, row["Change"], row.get("Add request") or lr.NoReportScope.NATIVE_RECORD)
    events = review_events.decode(row.get("Review log", ""))
    log = tuple(_event(key, event) for event in events)
    return ChangeHistory((Publication(report, _details(path, row, slots), log,
                                      _exchanges(key, path, row, slots, events, item, members)),))


def join(first: ChangeHistory, second: ChangeHistory) -> ChangeHistory:
    return ChangeHistory(first.changes + second.changes)


def delivers(item: ListItem, history: ChangeHistory) -> bool:
    return (item.state is lr.ItemState.NEW and lr.item_type(item) is lr.ItemType.TASK
            and any(not change.details.get("verdict")
                    and not item.record_details.get(change.report.evidence_key, {}).get("verdict")
                    for change in history.changes))


def _conversation(item: ListItem, pairs: tuple[ex.FiledExchange, ...]) -> ListItem:
    if not pairs:
        return item
    merged = the_list.MovedQuestion(pairs).merged(item)
    wanted = {ex.exchange_message_id(pair) for pair in pairs}
    conversation = item.conversation or ex.Conversation(ex.ConversationOrigin.FROM_NATE, "", ex.ConversationTurn.NATE, ())
    saved = {message.id: message for message in conversation.messages}
    replies = conversation.replies()
    for pair in merged:
        identity = ex.exchange_message_id(pair)
        if identity not in wanted:
            continue
        slot = pair.binding.slot_id if isinstance(pair.binding, ex.ExchangeBinding) else ""
        messages = [ex.Message(identity, pair.asker, pair.question, pair.asked_at, source_slot=slot)]
        if isinstance(pair.answer, ex.ExchangeAnswer):
            messages.append(ex.Message(identity + "/reply", pair.answerer, pair.answer.text, pair.answer.time,
                                       identity, action=ex.ConversationAction.REPLY))
        for message in messages:
            held = saved.get(message.id) or replies.get(message.reply_to)
            if held:
                if (held.words, held.reply_to) != (message.words, message.reply_to):
                    raise ListError(f"{item.id}: conflicting message for {message.id}.")
            else:
                conversation = replace(conversation, first=conversation.first or message.id,
                                       messages=(*conversation.messages, message))
                saved[message.id] = message
    return replace(item, filed_exchanges=merged, conversation=conversation)


def _attach(item: ListItem, change: Publication) -> ListItem:
    report = change.report
    key = report.evidence_key
    prior = next((r for r in lr.item_reports(item) if r.kind is report.kind and r.evidence_key == key), None)
    if prior and (prior.words != report.words or prior.submission_scope != report.submission_scope):
        raise ListError(f"{item.id}: conflicting report for {key}.")
    if item.item_type is lr.NoItemType.ABSENT and not lr.item_reports(item):
        item = replace(item, item_type=lr.item_type(item))
    if not prior:
        item = lr.with_report(item, report)
    details = dict(cast(dict[str, object], item.record_details.get(key, {})))
    for name, value in change.details.items():
        if name in details and details[name] != value and details[name] and value:
            raise ListError(f"{item.id}: conflicting {name} for {key}.")
        if name not in details or value:
            details[name] = value
    previous = tuple(entry for entry in item.log if dict(entry.extra_keys).get("change") == key)
    if previous != change.events[:len(previous)]:
        raise ListError(f"{item.id}: conflicting log for {key}.")
    item = replace(item, reviews=item.reviews if key in item.reviews else (*item.reviews, key),
                   record_details={**item.record_details, key: details}, log=item.log + change.events[len(previous):])
    return _conversation(item, change.exchanges)


def missing(item: ListItem, history: ChangeHistory) -> ChangeHistory | HistoryPresent:
    pending = tuple(change for change in history.changes if _attach(item, change) != item)
    if delivers(item, history):
        return history
    return ChangeHistory(pending) if pending else HistoryPresent.MATCH


def _age(key: str, details: new_records.ChangeDetails) -> tuple[str, int]:
    return details["live"], int(key.rsplit("/", 1)[1][1:])


def apply(item: ListItem, history: ChangeHistory, moment: datetime) -> ListItem:
    deliver = delivers(item, history)
    for change in history.changes:
        item = _attach(item, change)
    if deliver:
        pending = (change for change in history.changes if not item.record_details[change.report.evidence_key].get("verdict"))
        latest = max(pending, key=lambda change: _age(change.report.evidence_key, change.details))
        state = lr.ItemState.DELIVERED
        event = lr.ItemChange(moment, lr.FieldChange("Updated", {"state": state}), "change move")
        item = replace(item, state=state, eta=lr.EtaStatus.DELIVERED, log=(*item.log, event),
                       next_step=" ".join(latest.details["check"].split()))
    return item


def save(keeper: staff.StaffId, identity: str, history: ChangeHistory, moment: datetime) -> None:
    the_list.save_moved_item(keeper, identity, lambda item: apply(item, history, moment), MOVED_FIELDS)


def seen_path() -> Path:
    return change_routing.review_root() / change_page.CONSOLE_FOLDER / console.SEEN_NAME


def mark_seen(keeper: staff.StaffId, identities: Iterable[str]) -> None:
    shown = frozenset(list_page.ListRecord(keeper, lr.load(keeper, identity)).delivery_key for identity in identities)
    if shown:
        console.update_seen_items(change_routing.review_root(), list_page.DELIVERED_NEWS_SCOPE, lambda current: current | shown)


def _check_original(item: ListItem, original: ListItem) -> None:
    additions = {"report", "later_reports", "reviews", "record_details", "filed_exchanges", "conversation",
                 "log", "item_type", "state", "eta", "next_step"}
    for field in fields(original):
        if field.name not in additions and getattr(item, field.name) != getattr(original, field.name):
            raise ListError(f"{item.id}: the move changed {field.name}.")
    expected_type = original.item_type
    if expected_type is lr.NoItemType.ABSENT and not lr.item_reports(original):
        expected_type = lr.item_type(original)
    if item.item_type != expected_type or lr.item_type(item) != lr.item_type(original):
        raise ListError(f"{item.id}: the type changed.")
    reports = lr.item_reports(original)
    if (lr.item_reports(item)[:len(reports)] != reports or item.log[:len(original.log)] != original.log
            or item.reviews[:len(original.reviews)] != original.reviews):
        raise ListError(f"{item.id}: an original report, event or link changed.")
    for key, details in original.record_details.items():
        if key not in item.record_details or any(item.record_details[key].get(k) != v for k, v in details.items()):
            raise ListError(f"{item.id}: original details changed for {key}.")
    if original.conversation:
        old = original.conversation
        if (not item.conversation or item.conversation.messages[:len(old.messages)] != old.messages
                or item.conversation.first != old.first or item.conversation.origin != old.origin
                or item.conversation.turn != old.turn or old.cancelled != item.conversation.cancelled):
            raise ListError(f"{item.id}: original conversation changed.")
    for prior, saved in zip(original.filed_exchanges, item.filed_exchanges):
        if (prior.source_key != saved.source_key or prior.exchange_id != saved.exchange_id
                or prior.source != saved.source or prior.question != saved.question
                or prior.direction != saved.direction or prior.asker != saved.asker
                or isinstance(prior.asked_at, datetime) and prior.asked_at != saved.asked_at
                or isinstance(prior.answer, ex.ExchangeAnswer) and (
                    not isinstance(saved.answer, ex.ExchangeAnswer) or prior.answer.text != saved.answer.text
                    or isinstance(prior.answer.time, datetime) and prior.answer.time != saved.answer.time
                    or prior.answer.read is not ex.AnswerRead.UNKNOWN and prior.answer.read != saved.answer.read
                    or prior.answerer != ex.UNRECORDED_ANSWERER and prior.answerer != saved.answerer
                    or isinstance(prior.binding, ex.ExchangeBinding) and prior.binding != saved.binding)):
            raise ListError(f"{item.id}: original exchange changed for {prior.source_key}.")
    if len(original.filed_exchanges) > len(item.filed_exchanges):
        raise ListError(f"{item.id}: missing original exchange.")


def _check_state(item: ListItem, original: ListItem) -> None:
    pending: list[tuple[str, new_records.ChangeDetails]] = []
    if original.state is lr.ItemState.NEW and lr.item_type(original) is lr.ItemType.TASK:
        for report in lr.item_reports(item):
            key = report.evidence_key
            if report.kind is lr.ReportKind.CHANGE and re.fullmatch(r"[^/]+/[CAD]\d+", key):
                details = cast(new_records.ChangeDetails, item.record_details.get(key, {}))
                if "merged" in details and not details.get("verdict") and not details.get("withdrawn"):
                    pending.append((key, details))
    additions = [entry for entry in item.log[len(original.log):] if isinstance(entry.what, lr.FieldChange)]
    if not pending:
        if additions or (item.state, item.eta, item.next_step) != (original.state, original.eta, original.next_step):
            raise ListError(f"{item.id}: unexpected delivery.")
        return
    _, newest = max(pending, key=lambda pair: _age(*pair))
    if (item.state is not lr.ItemState.DELIVERED or item.eta is not lr.EtaStatus.DELIVERED
            or item.next_step != " ".join(newest["check"].split()) or len(additions) != 1
            or additions[0].what != lr.FieldChange("Updated", {"state": lr.ItemState.DELIVERED})
            or additions[0].time != item.state_entered):
        raise ListError(f"{item.id}: wrong delivery.")


def _check_messages(key: str, item: ListItem, original: ListItem, slots: dict[str, object],
                    events: tuple[review_events.ReviewLog, ...], members: staff.StaffSnapshot,
                    logged: dict[str, ex.FiledExchange]) -> None:
    pairs = {pair.exchange_id: pair for pair in item.filed_exchanges if pair.source_key == key}
    old = {pair.exchange_id: pair for pair in original.filed_exchanges if pair.source_key == key}
    messages = {message.id: message for message in item.conversation.messages} if item.conversation else {}
    replies = item.conversation.replies() if item.conversation else {}
    current = cast(dict[str, str], slots.get("question") or {})
    questions = dict(cast(dict[str, str], slots.get("earlier_questions", {})))
    if current:
        questions[current["question_id"]] = current["text"]
    expected = set(logged) | {"question:" + tag for tag in questions}
    if pairs.keys() != expected | old.keys():
        raise ListError(f"{key}: wrong exchange IDs.")
    for identity in expected:
        pair = pairs[identity]
        binding = pair.binding
        message_id = key + "/" + identity
        prompt = messages.get(message_id)
        if (not isinstance(binding, ex.ExchangeBinding) or pair.source is not ex.Source.SCOPED_REPLY
                or pair.direction is not ex.Direction.ANSWER_TO_NATE or pair.asker != ex.Nate.USER
                or not prompt or prompt.sender != pair.asker or prompt.words != pair.question
                or prompt.time != pair.asked_at or prompt.source_slot != binding.slot_id):
            raise ListError(f"{key}: wrong question for {identity}.")
        answer = pair.answer
        if identity in logged:
            source = logged[identity]
            if (source.question != pair.question or source.asked_at != pair.asked_at
                    or identity not in old and source.binding != binding
                    or isinstance(source.answer, ex.ExchangeAnswer) and (
                        not isinstance(answer, ex.ExchangeAnswer) or source.answer.text != answer.text
                        or source.answer.time != answer.time or source.answerer != pair.answerer)):
                raise ListError(f"{key}: wrong log pair for {identity}.")
        tag = identity.removeprefix("question:")
        if tag in questions:
            if pair.question != questions[tag] or binding.slot_id != tag:
                raise ListError(f"{key}: wrong slot for {identity}.")
            for event in events:
                if event.feedback_request_id == tag and event.who == "nate" and event.time != pair.asked_at:
                    raise ListError(f"{key}: wrong question time for {tag}.")
            if tag == current.get("question_id"):
                if "answer" in current:
                    if (not isinstance(answer, ex.ExchangeAnswer) or answer.text != current["answer"]
                            or slots.get("answered_at") and answer.time != datetime.fromisoformat(str(slots["answered_at"]))
                            or slots.get("answered_by") and pair.answerer != ex.resolved_answerer(str(slots["answered_by"]), members)):
                        raise ListError(f"{key}: wrong answer for {tag}.")
                elif identity not in old and identity not in logged and answer is not ex.QuestionWithoutAnswer.OPEN:
                    raise ListError(f"{key}: the question closed.")
        if isinstance(answer, ex.ExchangeAnswer):
            reply = replies.get(message_id)
            if (not reply or reply.sender != pair.answerer or reply.words != answer.text or reply.time != answer.time
                    or reply.action is not ex.ConversationAction.REPLY):
                raise ListError(f"{key}: wrong reply for {identity}.")


def verify(key: str, path: Path, item: ListItem, original: ListItem, members: staff.StaffSnapshot) -> None:
    """Compare the stored item with the source columns, delivery slots and original item."""
    _check_original(item, original)
    row = _row(key, path).cells
    slots = _slots(path, row["#"])
    reports = [r for r in lr.item_reports(item) if r.kind is lr.ReportKind.CHANGE and r.evidence_key == key]
    if (len(reports) != 1 or reports[0].words != row["Change"] or reports[0].submission_scope != row.get("Add request", "")
            or key not in item.reviews or key not in item.record_details):
        raise ListError(f"{key}: wrong publication or link.")
    details = cast(new_records.ChangeDetails, item.record_details[key])
    for column, field in (("Merged", "merged"), ("On the Mac build", "mac_build"), ("How to check", "check"),
                          ("Production", "production"), ("Producer", "producer"), ("Image", "image"),
                          ("Urgency", "urgency"), ("Kind", "kind"), ("Saved blank fields", "saved_blank_fields"),
                          ("Add request", "request")):
        if details.get(field) != row.get(column, ""):
            raise ListError(f"{key}: wrong {column}.")
    live = row.get("Merged", "").split("·")[0].strip()
    if (details.get("listing") != path.name or details.get("live") != live or not details.get("from_record")
            or details.get("merge") != _merge(row.get("Merged", ""))
            or details.get("withdrawn") != (row.get("Verdict") == tables.WITHDRAWN)
            or re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d", live) and details.get("live_at") != live):
        raise ListError(f"{key}: wrong publication details.")
    if row.get("Verdict"):
        if details.get("verdict") != {"words": row["Verdict"], "date": row.get("Date", "")}:
            raise ListError(f"{key}: wrong verdict.")
    elif details.get("verdict") != original.record_details.get(key, {}).get("verdict"):
        raise ListError(f"{key}: unexpected verdict.")
    validation = dict(cast(dict[str, object], slots.get("validation") or {}))
    validation.update({k: slots[k] for k in ("handed_at", "waiting_why", "completed_validation") if k in slots})
    if details.get("validation", {}) != validation:
        raise ListError(f"{key}: wrong validation.")
    events = review_events.decode(row.get("Review log", ""))
    log = [entry for entry in item.log if dict(entry.extra_keys).get("change") == key]
    if len(events) != len(log):
        raise ListError(f"{key}: wrong number of review events.")
    for source, saved in zip(events, log, strict=True):
        extra = dict(saved.extra_keys)
        if (source.time.isoformat() != saved.time.isoformat() or source.who != saved.source
                or source.words != extra.get("words", saved.what) or source.feedback_request_id != extra.get("request")
                or "words" in extra and saved.what != " ".join(source.words.splitlines())):
            raise ListError(f"{key}: wrong review event.")
    _check_messages(key, item, original, slots, events, members, _logged_pairs(key, path, row, events, original, members))
    _check_state(item, original)


def body_matches(old: dict[str, str], new: dict[str, str], delivered: bool, count: int, digest: str) -> bool:
    """Compare the original body and the exact bytes of the planned log lines."""
    before, after = old["$body"], new["$body"]
    if delivered:
        start = len(lr.NEXT_STEP_SECTION)
        if not after.startswith(lr.NEXT_STEP_SECTION):
            return False
        before = before[start + int(old["next_step_length"]):]
        after = after[start + int(new["next_step_length"]):]
    if not after.startswith(before):
        return False
    tail = after[len(before):]
    if count == 0 and not delivered:
        return not tail and digest == sha256().hexdigest()
    if tail and not before.endswith("\n"):
        if not tail.startswith("\n"):
            return False
        tail = tail[1:]
    lines = tail.split("\n") if tail else []
    if len(lines) != count + int(delivered):
        return False
    if delivered:
        line = lines.pop()
        try:
            raw = cast(dict[str, str], json.loads(line[2:]))
            moment = lr.required_time(raw["time"])
        except (ValueError, KeyError, TypeError):
            return False
        entry = lr.ItemChange(moment, lr.FieldChange("Updated", {"state": lr.ItemState.DELIVERED}), "change move")
        if line != the_list.moved_log_lines((entry,)):
            return False
    return sha256("\n".join(lines).encode()).hexdigest() == digest


def change_source(path: Path, key: str) -> None:
    """Change one row for the fault check in the sealed copy."""
    number = key.partition("/")[2].encode()
    lines = path.read_bytes().splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.startswith(b"|") and line.split(b"|", 2)[1].strip() == number:
            lines[index] = line.replace(b"|", b"| ", 1)
            _ = path.write_bytes(b"".join(lines))
            return
    raise ListError(f"{key}: no row for the proof.")


def change_history(keeper: staff.StaffId, identity: str) -> None:
    """Remove the change details for the fault check in the sealed copy."""
    store = lr.item_store(keeper)
    headers, body = store.read(identity)
    store.write(identity, {**headers, "record_details": "{}"}, body)
