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
from hashlib import file_digest, sha256
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from scripts.lib import conf
from scripts.production import change_review as tables, change_routing, list_exchange as ex, list_records as lr
from scripts.production import item_changes, new_records, staff, the_list
from scripts.production.list_records import ListError, ListItem
from scripts.review_links import answer_sources, change_page, console, image_store, item_links, list_page, question_path, review_events, review_items

MOVED_FIELDS = frozenset(("reviews", "report", "later_reports", "later_report_review_keys", "item_type",
                          "record_details", "conversation", "filed_exchanges", "state", "eta", "eta_kind",
                          "next_step_length", "marks", "needs_me_sentence"))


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
    snapshot = tables.source_snapshot(path)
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


def source_events(key: str, path: Path) -> tuple[review_events.ReviewLog, ...]:
    return review_events.decode(_row(key, path).cells.get("Review log", ""))


def source_verdicts() -> dict[str, str]:
    """Read the original verdict cells for the proof before the move."""
    return {key: _row(key, path).cells.get("Verdict", "") for key, path, _ in records()}


def pictures() -> dict[str, Path]:
    root = change_routing.review_root() / image_store.CHANGE_FOLDER
    return {name: root / name for key, path, _ in records() if (name := _row(key, path).cells.get("Image"))}


def _picture_contents(folder: Path) -> dict[Path, str]:
    checksums: dict[Path, str] = {}
    for path in folder.rglob("*"):
        if path.is_file():
            with path.open("rb") as stream:
                checksums[path] = file_digest(stream, "sha256").hexdigest()
    return checksums


def picture_files() -> dict[Path, str]:
    return {path: digest for folder in pictures().values() for path, digest in _picture_contents(folder).items()}


def picture_digests() -> dict[str, str]:
    result: dict[str, str] = {}
    for name, folder in pictures().items():
        files = {str(path.relative_to(folder)): digest for path, digest in _picture_contents(folder).items()}
        result[name] = sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() if image_store.RECORD in files else "missing"
    return result


def picture_summary() -> str:
    folders = pictures()
    missing = sorted(name for name, folder in folders.items() if not (folder / image_store.RECORD).is_file())
    return f"{len(folders)} picture IDs, {len(missing)} without a manifest: {', '.join(missing) or 'none'}"


def link_holders(rows: Iterable[lr.ScannedListRow]) -> dict[str, str]:
    candidates: dict[str, list[lr.ScannedListRow]] = {}
    for row in rows:
        for key in row.item.reviews:
            candidates.setdefault(key, []).append(row)
    return {key: item_links.select_old_item(frozenset({key}), holders).item.id for key, holders in candidates.items()}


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


@dataclass(frozen=True)
class DeliverySlots:
    fields: dict[str, object]
    digest: str


@lru_cache(maxsize=8192)
def _delivery(path: Path, revision: tuple[int, int, int]) -> DeliverySlots:
    data = path.read_bytes()
    if _stamp(path) != revision:
        raise ListError(f"{path} changed during the read.")
    return DeliverySlots(cast(dict[str, object], json.loads(data)), sha256(data).hexdigest())


def _slots(path: Path, number: str) -> DeliverySlots:
    file = change_routing.delivery_path(change_routing.review_root(), path, number)
    try:
        revision = _stamp(file)
    except FileNotFoundError:
        return DeliverySlots({}, "absent")
    return _delivery(file, revision)


def slot_digest(key: str, path: Path) -> str:
    return _slots(path, _row(key, path).cells["#"]).digest


def _completed_check(row: dict[str, str], validation: dict[str, object]) -> bool:
    """A completed slot without an attempt needs evidence from its original verdict."""
    if (not validation.get("completed_validation") or validation.get("attempt") or validation.get("result")
            or not row.get("Verdict") or not tables.lands(row["Verdict"])):
        return False
    try:
        handed = datetime.fromisoformat(str(validation.get("handed_at", "")))
    except ValueError:
        handed = None
    for event in review_events.decode(row.get("Review log", "")):
        if handed and handed.tzinfo and event.time.tzinfo and event.time < handed:
            continue
        if (event.feedback_request_id.startswith(tables.LIST_VERDICT_MARK)
                or event.words.startswith((tables.WITHDRAWAL_PREFIX, tables.VALIDATION_FAULT_PREFIX))
                or event.who == tables.BACKFILL_CLOSER):
            return False
    return True


def details(path: Path, row: dict[str, str], slots: dict[str, object]) -> new_records.ChangeDetails:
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
    question = cast(dict[str, str], slots.get("question") or {})
    if question.get("kind") == "feedback":
        details["feedback_ids"] = [question["question_id"]]
    validation = dict(cast(dict[str, object], slots.get("validation") or {}))
    for name in ("waiting_why", "handed_at", "completed_validation"):
        if name in slots:
            validation[name] = slots[name]
    if _completed_check(row, validation):
        validation.update(attempt=validation["completed_validation"], result=row["Verdict"])
    if validation or "validation" in slots:
        details["validation"] = cast(new_records.ChangeValidation, cast(object, validation))
    return details


def _prompts(events: tuple[review_events.ReviewLog, ...], questions: dict[str, str]) -> dict[int, str]:
    """Match an untagged event to a slot only when each identifies the other uniquely."""
    words: dict[int, str] = {}
    for index, event in enumerate(events):
        label, _, text = event.words.partition(": ")
        if event.who == "nate" and label.lower() in ("question", "feedback", "feedback sent", "followup") and text:
            words[index] = text
    result: dict[int, str] = {}
    for index, text in words.items():
        tag = events[index].feedback_request_id
        if not tag and list(words.values()).count(text) == 1:
            matches = [name for name, prompt in questions.items() if prompt == text]
            if len(matches) == 1:
                tag = matches[0]
        result[index] = "question:" + tag if tag else f"log:{index}:{answer_sources.event_digest(events[index])}"
    return result


def _untagged_reply(events: tuple[review_events.ReviewLog, ...], prompts: dict[int, str], tag: str,
                    slots: dict[str, object]) -> tuple[review_events.ReviewLog, ex.LoggedReply] | None:
    """Find the event of a slot answer by its exact words, when one event has them and its prompt comes first."""
    answer = cast(dict[str, str], slots["question"])["answer"]
    asked = [index for index, name in prompts.items() if name == "question:" + tag]
    replies = [(index, event) for index, event in enumerate(events)
               if review_events.is_staff_reply(event) and event.words[8:] == answer]
    if len(asked) != 1 or len(replies) != 1:
        return None
    position, event = replies[0]
    if event.feedback_request_id or event.time <= events[asked[0]].time:
        return None
    if slots.get("answered_at") and datetime.fromisoformat(str(slots["answered_at"])) != event.time:
        return None
    return event, ex.LoggedReply(position, answer_sources.event_digest(event))


def _direct_replies(events: tuple[review_events.ReviewLog, ...], prompts: dict[int, str], pairs: dict[str, ex.FiledExchange],
                    slots: dict[str, object]) -> dict[str, tuple[review_events.ReviewLog, ex.LoggedReply]]:
    """Pair a prompt without a request ID with the only staff reply before the next event of nate."""
    used = {pair.binding.reply.position for pair in pairs.values()
            if isinstance(pair.binding, ex.ExchangeBinding) and isinstance(pair.binding.reply, ex.LoggedReply)}
    question = cast(dict[str, str], slots.get("question") or {})
    if "answer" in question and (found := _untagged_reply(events, prompts, question["question_id"], slots)):
        used.add(found[1].position)
    result: dict[str, tuple[review_events.ReviewLog, ex.LoggedReply]] = {}
    for index, identity in prompts.items():
        if not identity.startswith("log:") or identity in pairs:
            continue
        end = next((later for later in range(index + 1, len(events))
                    if events[later].who == "nate" or events[later].recorded_for_nate()), len(events))
        replies = [later for later in range(index + 1, end) if review_events.is_staff_reply(events[later])]
        if len(replies) != 1 or replies[0] in used:
            continue
        event = events[replies[0]]
        if not event.feedback_request_id and event.time > events[index].time:
            result[identity] = event, ex.LoggedReply(replies[0], answer_sources.event_digest(event))
    return result


def _logged_pairs(key: str, path: Path, row: dict[str, str], events: tuple[review_events.ReviewLog, ...],
                  item: ListItem, members: staff.StaffSnapshot, prompts: dict[int, str],
                  slots: dict[str, object]) -> dict[str, ex.FiledExchange]:
    """Use the live reader for tagged replies and older pairs without a slot ID.

    A slot answer can hold a rewritten form of the words in the log. The item then has the slot answer.
    """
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
    current = cast(dict[str, str], slots.get("question") or {})
    pairs: dict[str, ex.FiledExchange] = {}
    for accepted in verifier.resolve(key, ()).exchanges:
        pair = ex.FiledExchange.from_exchange(accepted)
        binding = pair.binding
        if isinstance(binding, ex.ExchangeBinding) and isinstance(binding.question, ex.QuestionEvent):
            position = binding.question.position
            identity = prompts.get(position, pair.exchange_id)
            if identity.startswith("question:") and pair.exchange_id.startswith("log:"):
                origin = replace(binding.question, slot_id=identity.removeprefix("question:"))
                pair = replace(pair, exchange_id=identity, binding=replace(binding, question=origin))
            elif position in prompts:
                prompts[position] = pair.exchange_id
        if pair.exchange_id not in prompts.values():
            continue
        if (pair.exchange_id == "question:" + current.get("question_id", "") and "answer" in current
                and isinstance(pair.answer, ex.ExchangeAnswer) and pair.answer.text != current["answer"]):
            continue
        if pair.exchange_id in pairs and pairs[pair.exchange_id] != pair:
            raise ListError(f"{key}: conflicting exchange for {pair.exchange_id}.")
        pairs[pair.exchange_id] = pair
    return pairs


def _read_mark(row: dict[str, str], when: datetime | ex.TimeNotRecorded,
               events: tuple[review_events.ReviewLog, ...]) -> ex.AnswerRead:
    """Use the read events of nate as the live reader does. Without one, an answer is unread until the change has a verdict."""
    if answer_sources.nate_read(when, events):
        return ex.AnswerRead.READ
    if not row.get("Verdict") and isinstance(when, datetime) and question_path.has_unread_answer(when, events):
        return ex.AnswerRead.UNREAD
    return ex.AnswerRead.UNKNOWN


def exchanges(key: str, path: Path, row: dict[str, str], slots: dict[str, object],
               events: tuple[review_events.ReviewLog, ...], item: ListItem,
               members: staff.StaffSnapshot) -> tuple[ex.FiledExchange, ...]:
    earlier = cast(dict[str, str], slots.get("earlier_questions", {}))
    questions = dict(earlier)
    current = cast(dict[str, str], slots.get("question") or {})
    active = current.get("question_id", "")
    if active:
        if active in questions and questions[active] != current["text"]:
            raise ListError(f"{key}: conflicting question for {active}.")
        questions[active] = current["text"]
    identities = _prompts(events, questions)
    pairs = _logged_pairs(key, path, row, events, item, members, identities, slots)
    direct = _direct_replies(events, identities, pairs, slots)
    for index, identity in identities.items():
        event = events[index]
        text = event.words.partition(": ")[2]
        if identity in pairs and pairs[identity].question != text:
            raise ListError(f"{key}: conflicting question for {identity}.")
        if identity.removeprefix("question:") in questions or identity in pairs:
            continue
        origin = ex.QuestionSlot(event.feedback_request_id) if event.feedback_request_id else ex.QuestionEvent(index)
        author, answer, reply_origin = ex.UNRECORDED_ANSWERER, ex.QuestionWithoutAnswer.CLOSED, ex.ReplyWithoutEvent.NO_ANSWER
        if identity in direct:
            reply, reply_origin = direct[identity]
            author = ex.resolved_answerer(reply.who, members)
            answer = ex.ExchangeAnswer(reply.words[8:], reply.time, _read_mark(row, reply.time, events))
        pairs[identity] = ex.FiledExchange(ex.Source.SCOPED_REPLY, key, identity, ex.Direction.ANSWER_TO_NATE,
                                           text, event.time, ex.Nate.USER, author, answer,
                                           binding=ex.ExchangeBinding(origin, reply_origin))
    for tag, words in questions.items():
        identity = "question:" + tag
        prompts = [events[index] for index, name in identities.items() if name == identity]
        if any(event.words.partition(": ")[2] != words for event in prompts):
            raise ListError(f"{key}: conflicting question for {tag}.")
        asked = prompts[0].time if len(prompts) == 1 else ex.TimeNotRecorded.ABSENT
        answer: ex.ExchangeAnswer | ex.QuestionWithoutAnswer = ex.QuestionWithoutAnswer.OPEN
        author: staff.StaffId | ex.RecordedAnswerer = ex.UNRECORDED_ANSWERER
        reply_origin: ex.ReplyOrigin = ex.ReplyWithoutEvent.NO_ANSWER
        if tag == active and "answer" in current:
            when = datetime.fromisoformat(str(slots["answered_at"])) if slots.get("answered_at") else ex.TimeNotRecorded.ABSENT
            if slots.get("answered_by"):
                author = ex.resolved_answerer(str(slots["answered_by"]), members)
            reply_origin = ex.ReplyWithoutEvent.SLOT
            for event in events:
                if (event.feedback_request_id in (tag, "answer:" + tag) and review_events.is_staff_reply(event)
                        and event.words[8:] == current["answer"]):
                    reply_origin = ex.TaggedReply(event.feedback_request_id)
                    when = event.time
                    author = ex.resolved_answerer(event.who, members)
            if reply_origin is ex.ReplyWithoutEvent.SLOT and (found := _untagged_reply(events, identities, tag, slots)):
                event, reply_origin = found
                when = event.time
                author = ex.resolved_answerer(event.who, members)
            answer = ex.ExchangeAnswer(current["answer"], when, _read_mark(row, when, events))
        elif tag != active:
            answer = ex.QuestionWithoutAnswer.CLOSED
        pair = ex.FiledExchange(ex.Source.SCOPED_REPLY, key, identity, ex.Direction.ANSWER_TO_NATE,
                                words, asked, ex.Nate.USER, author, answer,
                                binding=ex.ExchangeBinding(ex.QuestionSlot(tag), reply_origin))
        if identity in pairs:
            held = replace(item, filed_exchanges=(pairs[identity],))
            pair, = the_list.MovedQuestion((pair,)).merged(held)
        pairs[identity] = pair
    order = dict.fromkeys((*identities.values(), *pairs))
    return tuple(pairs[identity] for identity in order)


def event(key: str, event: review_events.ReviewLog) -> lr.ItemChange:
    extra: tuple[tuple[str, object], ...] = (("change", key), ("request", event.feedback_request_id))
    words = event.words
    if "\n" in words or "\r" in words:
        # List notes have one line. Keep the exact text with the event.
        extra += (("words", words),)
        words = " ".join(words.splitlines())
    return lr.ItemChange(event.time, words, event.who, extra_keys=extra)


def read(key: str, path: Path, item: ListItem, members: staff.StaffSnapshot) -> ChangeHistory:
    row = _row(key, path).cells
    slots = _slots(path, row["#"]).fields
    report = lr.ListReport(lr.ReportKind.CHANGE, key, row["Change"], row.get("Add request") or lr.NoReportScope.NATIVE_RECORD)
    events = review_events.decode(row.get("Review log", ""))
    log = tuple(event(key, entry) for entry in events)
    pairs = exchanges(key, path, row, slots, events, item, members)
    if row.get("Verdict"):
        # A change with a verdict is done, so none of its questions waits. A live save can still add one later.
        pairs = tuple(replace(pair, answer=ex.QuestionWithoutAnswer.CLOSED)
                      if pair.answer is ex.QuestionWithoutAnswer.OPEN else pair for pair in pairs)
        if not row.get(tables.ITEM):
            # The List item never showed an answer of such a change, so the move adds no unread answer.
            pairs = tuple(replace(pair, answer=replace(pair.answer, read=ex.AnswerRead.READ))
                          if isinstance(pair.answer, ex.ExchangeAnswer) else pair for pair in pairs)
    return ChangeHistory((Publication(report, details(path, row, slots), log, pairs),))


def join(first: ChangeHistory, second: ChangeHistory) -> ChangeHistory:
    return ChangeHistory(first.changes + second.changes)


def _pending(item: ListItem, key: str) -> bool:
    return (not item.record_details[key].get("withdrawn")
            and tables.current_verdict(item_changes.cells(item, key)).kind is tables.ChangeVerdictKind.NONE)


def delivers(item: ListItem, history: ChangeHistory) -> bool:
    return (item.state is lr.ItemState.NEW and lr.item_type(item) is lr.ItemType.TASK
            and any(_pending(_attach(item, change), change.report.evidence_key) for change in history.changes))


def _change_questions(pairs: tuple[ex.FiledExchange, ...]) -> dict[str, ex.FiledExchange]:
    return {ex.exchange_message_id(pair): pair for pair in pairs
            if item_changes.native(pair.source_key) or re.fullmatch(r"[^/]+/[CAD]\d+", pair.source_key)}


def _change_turn(state: lr.ItemState, previous: staff.StaffId | ex.ConversationTurn,
                 thread: ex.Conversation) -> staff.StaffId | ex.ConversationTurn:
    reopen = state is lr.ItemState.ANSWERED or previous is ex.ConversationTurn.NATE
    turn = thread.next_turn(end=state is lr.ItemState.CLOSED, reopen=reopen)
    if turn is ex.ConversationTurn.NATE and previous is ex.ConversationTurn.CLOSED:
        return ex.ConversationTurn.CLOSED
    return turn


def conversation(item: ListItem, pairs: tuple[ex.FiledExchange, ...]) -> ListItem:
    merged = the_list.MovedQuestion(pairs).merged(item) if pairs else item.filed_exchanges
    questions = _change_questions(merged)
    if not pairs and (not item.conversation or not questions):
        return item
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
    # A live save can close a previous question without adding a new pair.
    cancelled = set(conversation.cancelled)
    messages_with_recipients: list[ex.Message] = []
    for message in conversation.messages:
        if pair := questions.get(message.id):
            if pair.answer is ex.QuestionWithoutAnswer.OPEN and message.recipient is None:
                message = replace(message, recipient=item.producer)
            elif pair.answer is ex.QuestionWithoutAnswer.CLOSED and message.recipient is not None:
                cancelled.add(message.id)
        messages_with_recipients.append(message)
    conversation = replace(conversation, messages=tuple(messages_with_recipients), cancelled=frozenset(cancelled))
    turn = _change_turn(item.state, conversation.turn, conversation)
    return replace(item, filed_exchanges=merged, conversation=replace(conversation, turn=turn))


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
        if name == "feedback_ids":
            ids = cast(list[str], details.get(name, []))
            details[name] = ids + [tag for tag in cast(list[str], value) if tag not in ids]
            continue
        if name == "validation" and name in details:
            held = cast(dict[str, object], details[name])
            incoming = cast(dict[str, object], value)
            if any(held[k] != incoming[k] for k in held.keys() & incoming.keys()):
                raise ListError(f"{item.id}: conflicting validation for {key}.")
            details[name] = held | incoming
            continue
        if name in details and details[name] != value and details[name] and value:
            raise ListError(f"{item.id}: conflicting {name} for {key}.")
        if name not in details or value:
            details[name] = value
    previous = tuple(entry for entry in item.log if dict(entry.extra_keys).get("change") == key)
    if previous != change.events[:len(previous)]:
        raise ListError(f"{item.id}: conflicting log for {key}.")
    item = replace(item, reviews=item.reviews if key in item.reviews else (*item.reviews, key),
                   record_details={**item.record_details, key: details}, log=item.log + change.events[len(previous):])
    return conversation(item, change.exchanges)


def missing(item: ListItem, history: ChangeHistory) -> ChangeHistory | HistoryPresent:
    pending = tuple(change for change in history.changes if _attach(item, change) != item)
    if delivers(item, history):
        return history
    return ChangeHistory(pending) if pending else HistoryPresent.MATCH


def holds_only_the_move(item: ListItem, key: str, path: Path, members: staff.StaffSnapshot) -> bool:
    """Tell if the item holds one change as the move wrote it from its old row."""
    return missing(item, read(key, path, item, members)) is HistoryPresent.MATCH


def _age(key: str, details: new_records.ChangeDetails) -> tuple[str, int]:
    date = re.match(r"^\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d)?", details["live"])
    return date[0].replace("T", " ") if date else "", int(key.rsplit("/", 1)[1][1:])


def apply(item: ListItem, history: ChangeHistory, moment: datetime) -> ListItem:
    new_task = item.state is lr.ItemState.NEW and lr.item_type(item) is lr.ItemType.TASK
    first = item.conversation is None
    for change in history.changes:
        item = _attach(item, change)
    if first and item.conversation and item.conversation.turn is ex.ConversationTurn.NATE:
        # The old questions are history. The List shows no answer mark for them, as before the move.
        item = replace(item, conversation=replace(item.conversation, turn=ex.ConversationTurn.CLOSED))
    if new_task and (pending := [change for change in history.changes if _pending(item, change.report.evidence_key)]):
        latest = max(pending, key=lambda change: _age(change.report.evidence_key, change.details))
        state = lr.ItemState.DELIVERED
        event = lr.ItemChange(moment, lr.FieldChange("Updated", {"state": state}), "change move")
        item = replace(item, state=state, eta=lr.EtaStatus.DELIVERED, log=(*item.log, event),
                       next_step=" ".join(latest.details["check"].split()))
    return item


def history_digest(original: ListItem, result: ListItem) -> str:
    prior = {(pair.source_key, pair.exchange_id): pair for pair in original.filed_exchanges}
    pairs = tuple(pair for pair in result.filed_exchanges if prior.get((pair.source_key, pair.exchange_id)) != pair)
    messages = ""
    if result.conversation and result.conversation != original.conversation:
        start = len(original.conversation.messages) if original.conversation else 0
        messages = ex.encode_conversation(replace(result.conversation, messages=result.conversation.messages[start:]))
    reports = [(r.kind, r.evidence_key, r.words, r.submission_scope)
               for r in lr.item_reports(result)[len(lr.item_reports(original)):]]
    added = {key: value for key, value in result.record_details.items() if original.record_details.get(key) != value}
    return sha256(json.dumps([ex.encode(pairs), messages, reports, added], sort_keys=True).encode()).hexdigest()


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
    if original.state is lr.ItemState.NEW and item.state is lr.ItemState.DELIVERED:
        additions.update(("marks", "needs_me_sentence"))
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
        current = cast(dict[str, object], item.record_details.get(key, {}))
        if key not in item.record_details or any(current.get(k) != v for k, v in details.items()
                                                 if k not in ("validation", "feedback_ids")):
            raise ListError(f"{item.id}: original details changed for {key}.")
    old = original.conversation
    thread = item.conversation
    questions = _change_questions(item.filed_exchanges)
    if not questions:
        if thread != old:
            raise ListError(f"{item.id}: unrelated conversation changed.")
    elif thread:
        cancelled = set(old.cancelled if old else ())
        if old:
            prior_messages: list[ex.Message] = []
            for message in old.messages:
                if pair := questions.get(message.id):
                    if pair.answer is ex.QuestionWithoutAnswer.OPEN and message.recipient is None:
                        message = replace(message, recipient=item.producer)
                    if pair.answer is ex.QuestionWithoutAnswer.CLOSED and message.recipient is not None:
                        cancelled.add(message.id)
                prior_messages.append(message)
            if (thread.messages[:len(old.messages)] != tuple(prior_messages)
                    or thread.first != old.first or thread.origin != old.origin):
                raise ListError(f"{item.id}: original conversation changed.")
        expected = _change_turn(original.state, old.turn if old else ex.ConversationTurn.CLOSED, thread)
        if thread.turn != expected or thread.cancelled != frozenset(cancelled):
            raise ListError(f"{item.id}: wrong conversation turn or cancelled questions.")
    elif old:
        raise ListError(f"{item.id}: original conversation missing.")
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


def verify_item(item: ListItem, original: ListItem, keys: set[str], delivered: bool) -> None:
    """Limit additions to the keys whose rows passed the history check."""
    _check_original(item, original)
    _check_state(item, original)
    if (item.state != original.state) != delivered:
        raise ListError(f"{item.id}: delivery differs from the plan.")
    reviews = keys - set(original.reviews)
    added = item.reviews[len(original.reviews):]
    reports = lr.item_reports(original)
    missing = keys - {r.evidence_key for r in reports if r.kind is lr.ReportKind.CHANGE}
    extra = lr.item_reports(item)[len(reports):]
    if (set(added) != reviews or len(added) != len(reviews) or len(extra) != len(missing)
            or {r.evidence_key for r in extra if r.kind is lr.ReportKind.CHANGE} != missing
            or item.record_details.keys() != original.record_details.keys() | keys):
        raise ListError(f"{item.id}: links, reports or details differ from the plan.")
    for key in original.record_details.keys() - keys:
        if original.record_details[key] != item.record_details[key]:
            raise ListError(f"{item.id}: unrelated details changed for {key}.")
    held = {(pair.source_key, pair.exchange_id): pair for pair in original.filed_exchanges}
    allowed = {message.id for message in original.conversation.messages} if original.conversation else set[str]()
    replies = original.conversation.replies() if original.conversation else {}
    pairs = item.filed_exchanges
    if len({(pair.source_key, pair.exchange_id) for pair in pairs}) != len(pairs):
        raise ListError(f"{item.id}: duplicate exchange.")
    for pair in pairs:
        prior = held.get((pair.source_key, pair.exchange_id))
        if pair.source_key not in keys:
            if pair != prior:
                raise ListError(f"{item.id}: unplanned exchange for {pair.source_key}.")
            continue
        identity = ex.exchange_message_id(pair)
        allowed.add(identity)
        if isinstance(pair.answer, ex.ExchangeAnswer) and identity not in replies:
            allowed.add(identity + "/reply")
    messages = item.conversation.messages if item.conversation else ()
    if len({m.id for m in messages}) != len(messages) or any(m.id not in allowed for m in messages):
        raise ListError(f"{item.id}: unplanned conversation message.")


def _check_state(item: ListItem, original: ListItem) -> None:
    pending: list[tuple[str, new_records.ChangeDetails]] = []
    if original.state is lr.ItemState.NEW and lr.item_type(original) is lr.ItemType.TASK:
        for report in lr.item_reports(item):
            key = report.evidence_key
            if report.kind is lr.ReportKind.CHANGE and re.fullmatch(r"[^/]+/[CAD]\d+", key):
                details = cast(new_records.ChangeDetails, item.record_details.get(key, {}))
                if "merged" in details and _pending(item, key):
                    pending.append((key, details))
    additions = [entry for entry in item.log[len(original.log):] if isinstance(entry.what, lr.FieldChange)]
    if not pending:
        if additions or (item.state, item.eta, item.next_step) != (original.state, original.eta, original.next_step):
            raise ListError(f"{item.id}: unexpected delivery.")
        return
    _, newest = max(pending, key=lambda pair: _age(*pair))
    if (item.state is not lr.ItemState.DELIVERED or item.eta is not lr.EtaStatus.DELIVERED
            or item.next_step != " ".join(newest.get("check", "").split()) or len(additions) != 1
            or additions[0].what != lr.FieldChange("Updated", {"state": lr.ItemState.DELIVERED})
            or additions[0].time != item.state_entered):
        raise ListError(f"{item.id}: wrong delivery.")


def _check_messages(key: str, item: ListItem, original: ListItem, slots: dict[str, object],
                    events: tuple[review_events.ReviewLog, ...], members: staff.StaffSnapshot,
                    path: Path, row: dict[str, str]) -> None:
    pairs = {pair.exchange_id: pair for pair in item.filed_exchanges if pair.source_key == key}
    old = {pair.exchange_id: pair for pair in original.filed_exchanges if pair.source_key == key}
    messages = {message.id: message for message in item.conversation.messages} if item.conversation else {}
    replies = item.conversation.replies() if item.conversation else {}
    current = cast(dict[str, str], slots.get("question") or {})
    questions = dict(cast(dict[str, str], slots.get("earlier_questions", {})))
    if current:
        questions[current["question_id"]] = current["text"]
    prompts = _prompts(events, questions)
    logged = _logged_pairs(key, path, row, events, original, members, prompts, slots)
    direct = _direct_replies(events, prompts, logged, slots)
    expected = set(prompts.values()) | {"question:" + tag for tag in questions}
    if pairs.keys() != expected | old.keys():
        raise ListError(f"{key}: wrong exchange IDs.")
    for index, identity in prompts.items():
        event = events[index]
        pair = pairs[identity]
        if pair.question != event.words.partition(": ")[2] or pair.asked_at != event.time:
            raise ListError(f"{key}: wrong prompt at event {index}.")
        if identity not in logged and identity not in old and identity.removeprefix("question:") not in questions:
            origin = ex.QuestionSlot(event.feedback_request_id) if event.feedback_request_id else ex.QuestionEvent(index)
            if identity in direct:
                reply, reply_origin = direct[identity]
                if (not isinstance(pair.answer, ex.ExchangeAnswer) or pair.answer.text != reply.words[8:]
                        or pair.answer.time != reply.time or pair.answerer != ex.resolved_answerer(reply.who, members)
                        or pair.binding != ex.ExchangeBinding(origin, reply_origin)):
                    raise ListError(f"{key}: wrong or missing reply at event {index}.")
            elif (pair.answer is not ex.QuestionWithoutAnswer.CLOSED
                    or pair.binding != ex.ExchangeBinding(origin, ex.ReplyWithoutEvent.NO_ANSWER)):
                raise ListError(f"{key}: unverified reply at event {index}.")
    for identity in old.keys() - expected:
        if pairs[identity] != old[identity]:
            raise ListError(f"{key}: unrelated exchange changed.")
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
        prior = next((m for m in original.conversation.messages if m.id == message_id), None) if original.conversation else None
        recipient = prior.recipient if prior else None
        if answer is ex.QuestionWithoutAnswer.OPEN:
            recipient = recipient or item.producer
        if prompt.recipient != recipient:
            raise ListError(f"{key}: wrong recipient for {identity}.")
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
                    found = _untagged_reply(events, prompts, tag, slots)
                    if found and (answer.time, pair.answerer) != (
                            found[0].time, ex.resolved_answerer(found[0].who, members)):
                        raise ListError(f"{key}: wrong time or author of the answer for {tag}.")
                elif identity not in old and identity not in logged and answer is not (
                        ex.QuestionWithoutAnswer.CLOSED if row.get("Verdict") else ex.QuestionWithoutAnswer.OPEN):
                    raise ListError(f"{key}: wrong state of the question.")
        if isinstance(answer, ex.ExchangeAnswer):
            if not (identity in old and isinstance(old[identity].answer, ex.ExchangeAnswer)
                    or identity in logged and isinstance(logged[identity].answer, ex.ExchangeAnswer)
                    or identity in direct
                    or tag == current.get("question_id") and "answer" in current):
                raise ListError(f"{key}: unexpected answer for {identity}.")
            reply = replies.get(message_id)
            if (not reply or reply.sender != pair.answerer or reply.words != answer.text or reply.time != answer.time
                    or reply.action is not ex.ConversationAction.REPLY):
                raise ListError(f"{key}: wrong reply for {identity}.")


def verify(key: str, path: Path, item: ListItem, original: ListItem, members: staff.StaffSnapshot, *,
           grouped: bool = False) -> None:
    """Compare the stored item with the source columns, delivery slots and original item."""
    if not grouped:
        verify_item(item, original, {key}, item.state != original.state)
    row = _row(key, path).cells
    slots = _slots(path, row["#"]).fields
    reports = [r for r in lr.item_reports(item) if r.kind is lr.ReportKind.CHANGE and r.evidence_key == key]
    if (len(reports) != 1 or reports[0].words != row["Change"] or reports[0].submission_scope != row.get("Add request", "")
            or key not in item.reviews or key not in item.record_details):
        raise ListError(f"{key}: wrong publication or link.")
    details = cast(new_records.ChangeDetails, item.record_details[key])
    names = {"listing", "live", "from_record", "merge", "withdrawn"} | original.record_details.get(key, {}).keys()
    for column, field in (("Merged", "merged"), ("On the Mac build", "mac_build"), ("How to check", "check"),
                          ("Production", "production"), ("Producer", "producer"), ("Image", "image"),
                          ("Urgency", "urgency"), ("Kind", "kind"), ("Saved blank fields", "saved_blank_fields"),
                          ("Add request", "request")):
        names.add(field)
        if details.get(field) != row.get(column, ""):
            raise ListError(f"{key}: wrong {column}.")
    live = row.get("Merged", "").split("·")[0].strip()
    if re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d", live):
        names.add("live_at")
    if (details.get("listing") != path.name or details.get("live") != live or not details.get("from_record")
            or details.get("merge") != _merge(row.get("Merged", ""))
            or details.get("withdrawn") != (row.get("Verdict") == tables.WITHDRAWN)
            or re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d", live) and details.get("live_at") != live):
        raise ListError(f"{key}: wrong publication details.")
    if row.get("Verdict"):
        names.add("verdict")
        if details.get("verdict") != {"words": row["Verdict"], "date": row.get("Date", "")}:
            raise ListError(f"{key}: wrong verdict.")
    elif details.get("verdict") != original.record_details.get(key, {}).get("verdict"):
        raise ListError(f"{key}: unexpected verdict.")
    feedback = list(cast(list[str], original.record_details.get(key, {}).get("feedback_ids", [])))
    question = cast(dict[str, str], slots.get("question") or {})
    if question.get("kind") == "feedback":
        names.add("feedback_ids")
        if question["question_id"] not in feedback:
            feedback.append(question["question_id"])
    if details.get("feedback_ids", []) != feedback:
        raise ListError(f"{key}: wrong feedback IDs.")
    validation = dict(cast(dict[str, object], original.record_details.get(key, {}).get("validation", {})))
    incoming = dict(cast(dict[str, object], slots.get("validation") or {}))
    incoming.update({k: slots[k] for k in ("handed_at", "waiting_why", "completed_validation") if k in slots})
    if _completed_check(row, incoming):
        incoming.update(attempt=incoming["completed_validation"], result=row["Verdict"])
    for name, value in incoming.items():
        if name in validation and validation[name] != value:
            raise ListError(f"{key}: conflicting validation for {name}.")
        validation[name] = value
    if incoming or "validation" in slots:
        names.add("validation")
    if details.keys() != names:
        raise ListError(f"{key}: unexpected detail fields.")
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
    _check_messages(key, item, original, slots, events, members, path, row)


@dataclass(frozen=True)
class ReleasedChange:
    path: Path
    original_item: str
    source_present: bool
    stored: bool


def verify_released(keeper: staff.StaffId, changes: dict[str, ReleasedChange], writes: tuple[str, ...],
                    rows: dict[str, lr.ScannedListRow], destinations: dict[str, lr.ScannedListRow],
                    before: dict[str, dict[str, str]], report_path: Path, members: staff.StaffSnapshot,
                    destination_faults: list[str], history_faults: list[str], route_faults: list[str]) -> None:
    """Check the history at release on the items that hold it now."""
    try:
        report = cast(dict[str, dict[str, dict[str, object]]], json.loads(report_path.read_bytes()))
    except (OSError, ValueError) as error:
        history_faults.append(f"Cannot read the move report: {error}")
        return
    store = lr.item_store(keeper)
    holders: dict[str, list[str]] = {}
    events: dict[str, list[lr.ItemChange]] = {}
    pairs: dict[tuple[str, str, str], ex.FiledExchange] = {}
    messages: dict[tuple[str, str], ex.Message] = {}
    targets = {key: row.item.id for key, row in destinations.items()}

    def log_key(log: tuple[lr.ItemChange, ...], index: int) -> str:
        entry = log[index]
        if (isinstance(entry.what, lr.PageRequest) and entry.what.request.startswith("change-verdict:")
                and index + 1 < len(log) and log[index + 1].time == entry.time):
            following = log[index + 1].what
            if isinstance(following, lr.ChangeVerdict):
                return following.evidence_key
        if isinstance(entry.what, lr.ChangeVerdict):
            return entry.what.evidence_key
        if isinstance(entry.what, lr.ReturnedAnswer):
            return entry.what.identity.source_key
        return str(dict(entry.extra_keys).get("change", ""))

    def matches(old: lr.ItemChange, saved: lr.ItemChange) -> bool:
        if old == saved:
            return True
        extra = dict(saved.extra_keys)
        request = str(extra.get("request", ""))
        if request.startswith(tables.LIST_VERDICT_MARK + "standalone-") and not dict(old.extra_keys).get("request"):
            extra["request"] = ""
            return old == replace(saved, extra_keys=tuple(extra.items()))
        return False

    origins = {key: change.original_item for key, change in changes.items()}
    originals = set(origins.values()) - {""}
    old_logs: dict[str, list[lr.ItemChange]] = {}
    for identity, row in rows.items():
        item = row.item
        for publication in lr.item_reports(item):
            if publication.kind is lr.ReportKind.CHANGE:
                holders.setdefault(publication.evidence_key, []).append(identity)
        for index, entry in enumerate(item.log):
            key = log_key(item.log, index)
            if key in origins and targets.get(key) == identity:
                events.setdefault(key, []).append(entry)
            if identity in originals and origins.get(key, identity) == identity:
                old_logs.setdefault(identity, []).append(entry)
        for pair in item.filed_exchanges:
            pairs[identity, pair.source_key, pair.exchange_id] = pair
        if item.conversation:
            for message in item.conversation.messages:
                messages[identity, message.id] = message

    def check_pair(identity: str, old: ex.FiledExchange) -> None:
        key = old.source_key
        held = pairs.get((identity, key, old.exchange_id))
        if held is None:
            history_faults.append(f"{key}: missing question {old.exchange_id} on {identity}.")
            return
        # A later save can answer the question, record a read, or add a fact that was not known.
        answer, author, asked = old.answer, old.answerer, old.asked_at
        if isinstance(answer, ex.ExchangeAnswer) and isinstance(held.answer, ex.ExchangeAnswer):
            time = answer.time if isinstance(answer.time, datetime) else held.answer.time
            answer = replace(answer, time=time, read=held.answer.read)
        elif isinstance(answer, ex.QuestionWithoutAnswer):
            answer, author = held.answer, held.answerer
        if author == ex.UNRECORDED_ANSWERER:
            author = held.answerer
        if not isinstance(asked, datetime):
            asked = held.asked_at
        if replace(old, answer=answer, answerer=author, asked_at=asked, binding=held.binding) != held:
            history_faults.append(f"{key}: changed question or reply {old.exchange_id} on {identity}.")

    def keeps(old: ex.Message, held: ex.Message | None) -> bool:
        """Compare the words and each known author and time. A delivery can change the other fields."""
        return (held is not None and (held.words, held.reply_to) == (old.words, old.reply_to)
                and (not isinstance(old.time, datetime) or held.time == old.time)
                and old.sender in (held.sender, ex.UNRECORDED_ANSWERER))

    def check_details(key: str, old: new_records.ChangeDetails, saved: new_records.ChangeDetails) -> None:
        for field in ("listing", "merge", "merged", "live", "live_at", "producer", "request", "from_record", "entry"):
            if old.get(field) != saved.get(field):
                history_faults.append(f"{key}: changed {field}.")
        verdicts = old.get("earlier_verdicts", []).copy()
        if verdict := old.get("verdict"):
            verdicts.append(verdict)
        for verdict in verdicts:
            if verdict != saved.get("verdict") and verdict not in saved.get("earlier_verdicts", []):
                history_faults.append(f"{key}: missing verdict.")
        attempts = old.get("earlier_validations", []).copy()
        if validation := old.get("validation"):
            attempts.append(validation)
        for validation in attempts:
            attempt = validation.get("attempt")
            if not attempt:
                continue
            current = item_changes.validation_attempt(saved, attempt)
            if (current is None or current.get("feedback", "") != validation.get("feedback", "")
                    or validation.get("result") and current.get("result") != validation.get("result")
                    or validation.get("completed_validation") == attempt and current.get("completed_validation") != attempt):
                history_faults.append(f"{key}: missing or changed validation {attempt}.")
        for tag in old.get("feedback_ids", []):
            if tag not in saved.get("feedback_ids", []):
                history_faults.append(f"{key}: missing feedback ID {tag}.")

    for key, change in changes.items():
        target = destinations.get(key)
        if not target and not change.original_item and not holders.get(key):
            if not change.stored:
                route_faults.append(f"{key}: no stored source.")
            continue
        if not target or holders.get(key) != [target.item.id] or target.keeper != keeper:
            route_faults.append(f"{key}: the old link does not open its only change report.")
            if not target or not holders.get(key):
                destination_faults.append(f"{key}: missing destination.")
            continue
        item = target.item
        if key not in item.record_details:
            history_faults.append(f"{key}: missing Details on {item.id}.")
            continue
        path = change.path
        if not change.source_present:
            continue
        try:
            saved_events = iter(events.get(key, ()))
            for index, source_event in enumerate(source_events(key, path)):
                expected = event(key, source_event)
                if not any(matches(expected, entry) for entry in saved_events):
                    history_faults.append(f"{key}: missing or changed event {index} on {item.id}.")
                    break
            if not change.original_item:
                publication, = read(key, path, item, members).changes
                check_details(key, publication.details, cast(new_records.ChangeDetails, item.record_details.get(key, {})))
                for pair in publication.exchanges:
                    check_pair(item.id, pair)
                    prompt_id = ex.exchange_message_id(pair)
                    prompt = messages.get((item.id, prompt_id))
                    if not prompt or (prompt.words, prompt.time, prompt.sender) != (pair.question, pair.asked_at, pair.asker):
                        history_faults.append(f"{key}: missing or changed question message {prompt_id}.")
                    if isinstance(pair.answer, ex.ExchangeAnswer):
                        reply = messages.get((item.id, prompt_id + "/reply"))
                        if (not reply or reply.reply_to != prompt_id or reply.sender != pair.answerer
                                or reply.words != pair.answer.text or reply.time != pair.answer.time):
                            history_faults.append(f"{key}: missing or changed reply to {prompt_id}.")
        except (OSError, ValueError) as error:
            history_faults.append(f"{key}: {error}")

    written = set(writes)
    for identity in sorted(originals):
        raw = before.get(identity, {})
        if identity not in rows or "$body" not in raw or identity in written and identity not in report:
            history_faults.append(f"{identity}: missing original item or move history.")
            continue
        fields = {name: value for name, value in raw.items() if not name.startswith("$")}
        original = lr.read_item(store, identity, fields, raw["$body"])
        log = iter(old_logs.get(identity, ()))
        transferred: dict[str, list[lr.ItemChange]] = {}
        for index, entry in enumerate(original.log):
            key = log_key(original.log, index)
            if key in origins and targets.get(key) != identity:
                transferred.setdefault(key, []).append(entry)
            elif not any(matches(entry, saved) for saved in log):
                history_faults.append(f"{key or identity}: missing original log entry on {identity}.")
                break
        for key, prior in transferred.items():
            moved = iter(events.get(key, ()))
            if not all(any(matches(old, saved) for saved in moved) for old in prior):
                history_faults.append(f"{key}: missing transferred log entry.")
        # The report keeps the checked history when a later delivery replaces its slot file.
        baseline = original.record_details
        exchanges_before = original.filed_exchanges
        thread = original.conversation
        if identity in written:
            after = report[identity]["after"]
            baseline = new_records.decode(str(after["record_details"] or ""))
            exchanges_before = ex.decode(json.dumps(after["filed_exchanges"] or []))
            thread = ex.decode_conversation(json.dumps(after["conversation"])) if after["conversation"] else None
        for key, prior_details in baseline.items():
            holder = targets.get(key, identity) if key in origins else identity
            details_now = rows[holder].item.record_details
            if key not in details_now:
                if key not in origins:
                    history_faults.append(f"{key}: missing original Details on {holder}.")
            elif key in origins:
                check_details(key, cast(new_records.ChangeDetails, prior_details),
                              cast(new_records.ChangeDetails, details_now[key]))
        for pair in exchanges_before:
            key = pair.source_key
            check_pair(targets.get(key, identity) if key in origins else identity, pair)
        if thread:
            owners: dict[str, str] = {}
            for message in thread.messages:
                key = owners.get(message.reply_to, message.id.rsplit("/", 1)[0])
                owners[message.id] = key
                holder = targets.get(key, identity) if key in origins else identity
                if not keeps(message, messages.get((holder, message.id))):
                    kind = "reply" if message.reply_to else "question"
                    history_faults.append(f"{key}: missing or changed {kind} message {message.id} on {holder}.")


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
